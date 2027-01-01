from __future__ import annotations

import os
from datetime import date, datetime, timedelta

import pendulum
from airflow.decorators import dag, task
from airflow.operators.python import get_current_context
from airflow.providers.postgres.hooks.postgres import PostgresHook

from nfs_fortaleza.nfse_nacional_load import (
    TABELA_EMITIDAS,
    credenciais_do_ambiente,
    sincronizar_emitidas,
)


POSTGRES_CONN_ID = os.getenv("NFSE_POSTGRES_CONN_ID", "postgres_prontocardio")
POSTGRES_SCHEMA = os.getenv("POSTGRES_SCHEMA", "api_prontocardio")
TABLE_NAME = os.getenv("NFSE_NACIONAL_EMITIDAS_TABLE", TABELA_EMITIDAS)
JANELA_DIAS = int(os.getenv("NFSE_NACIONAL_JANELA_DIAS", "30"))
REVISITAR_HORAS = float(os.getenv("NFSE_NACIONAL_REVISITAR_HORAS", "24"))


def _data(valor: object) -> date | None:
    """Aceita 'AAAA-MM-DD' ou 'DD/MM/AAAA' no conf da execução manual."""
    if not valor:
        return None
    texto = str(valor).strip()
    for formato in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            continue
    raise ValueError(f"Data inválida no conf: {texto!r} (use AAAA-MM-DD ou DD/MM/AAAA).")


@dag(
    dag_id="extracao_nfse_nacional_emitidas",
    description=(
        "Lê no Emissor Nacional (nfse.gov.br) as NFS-e EMITIDAS pelas inscrições "
        "do grupo, pela tela Visualizar (abas Pessoas, Serviço e Valores), de hora "
        "em hora, e grava em nfse_xml (mesma tabela das emitidas do ISS) as que "
        "o ISS Fortaleza não trouxe."
    ),
    schedule=os.getenv("NFSE_NACIONAL_EMITIDAS_SCHEDULE", "20 * * * *"),
    start_date=pendulum.datetime(2026, 12, 1, tz="America/Fortaleza"),
    catchup=False,
    max_active_runs=1,
    default_args={
        "owner": "airflow",
        "depends_on_past": False,
        "retries": 1,
        "retry_delay": timedelta(minutes=10),
        "execution_timeout": timedelta(hours=1),
    },
    tags=["nfse", "nfse_nacional", "extracao", "acompanhamento_particular"],
)
def extracao_nfse_nacional_emitidas():
    @task(task_id="extrair_e_carregar")
    def extrair_e_carregar() -> dict[str, object]:
        context = get_current_context()
        conf = context["dag_run"].conf or {}
        hoje = context["data_interval_end"].in_timezone("America/Fortaleza").date()
        fim = _data(conf.get("datafim")) or hoje
        inicio = _data(conf.get("datainicio")) or fim - timedelta(days=JANELA_DIAS - 1)

        conexao = PostgresHook(postgres_conn_id=POSTGRES_CONN_ID).get_conn()
        try:
            resumo = sincronizar_emitidas(
                conexao,
                POSTGRES_SCHEMA,
                credenciais_do_ambiente(os.environ),
                inicio,
                fim,
                tabela=TABLE_NAME,
                revisitar_apos=timedelta(hours=REVISITAR_HORAS),
            )
        finally:
            conexao.close()
        if resumo.falhas and not resumo.lidas:
            raise RuntimeError(f"Nenhuma NFS-e lida; {len(resumo.falhas)} falharam.")
        return resumo.as_dict()

    extrair_e_carregar()


dag = extracao_nfse_nacional_emitidas()
