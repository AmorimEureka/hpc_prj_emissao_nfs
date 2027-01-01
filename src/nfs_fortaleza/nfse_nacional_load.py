"""Carga das NFS-e recebidas e emitidas do Emissor Nacional no PostgreSQL.

Tabelas próprias (``nfse_nacional_recebidas`` e ``nfse_nacional_emitidas``),
com as colunas que a fila do Contas a Pagar usa de ``nfse_xml_tomador`` e mais:

* ``chave_acesso`` (PK): identifica a nota no ambiente nacional;
* ``situacao_nfse``: gerada / cancelada / substituida (eventos da nota);
* ``abas``: tudo o que a tela "Visualizar" mostra, por aba e painel.

A gravação é idempotente: ``INSERT ... ON CONFLICT (chave_acesso) DO UPDATE``.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping

from psycopg2 import sql
from psycopg2.extras import Json, execute_values

from nfs_fortaleza.nfse_nacional import ClienteNfseNacional, nota_para_linha

logger = logging.getLogger(__name__)

TABELA_PADRAO = "nfse_nacional_recebidas"
TABELA_EMITIDAS = "nfse_nacional_emitidas"

COLUNAS_TEXTO = (
    "inscricao_consulta", "situacao_nfse", "numero_nfse", "codigo_verificacao_nfse",
    "numero_dps", "serie_dps", "codigo_natureza_operacao",
    "prestador_cnpj", "prestador_razao_social", "prestador_nome_fantasia",
    "prestador_inscricao_municipal", "prestador_endereco", "prestador_numero_endereco",
    "prestador_complemento_endereco", "prestador_bairro", "prestador_cep",
    "prestador_municipio", "prestador_codigo_municipio", "prestador_uf",
    "prestador_email", "prestador_telefone", "prestador_simples_nacional",
    "tomador_cnpj", "tomador_razao_social", "tomador_endereco", "tomador_numero_endereco",
    "tomador_bairro", "tomador_cep", "tomador_uf", "tomador_email",
    "discriminacao", "codigo_item_lista_servico", "codigo_cnae", "codigo_tributacao",
    "codigo_nbs", "codigo_municipio_servico", "municipio_incidencia", "iss_retido",
    "motivo_cancelamento_nfse", "chave_acesso_substituta",
)
COLUNAS_VALOR = (
    "valor_servicos", "valor_deducoes", "valor_pis", "valor_cofins", "valor_inss",
    "valor_ir", "valor_csll", "outras_retencoes", "valor_iss", "valor_iss_retido",
    "base_calculo", "desconto_incondicionado", "desconto_condicionado",
    "valor_liquido_nfse",
)
COLUNAS_DATA_HORA = ("data_emissao", "data_hora", "cancelamento_data_hora")
COLUNAS = (
    ("chave_acesso",) + COLUNAS_TEXTO + ("competencia_nfse",) + COLUNAS_VALOR
    + ("aliquota",) + COLUNAS_DATA_HORA + ("abas",)
)


def ddl(schema: str, tabela: str = TABELA_PADRAO) -> list[sql.Composed]:
    alvo = sql.Identifier(schema, tabela)
    definicoes = [sql.SQL("chave_acesso varchar(50) PRIMARY KEY")]
    definicoes += [sql.SQL("{} text").format(sql.Identifier(c)) for c in COLUNAS_TEXTO]
    definicoes.append(sql.SQL("competencia_nfse date"))
    definicoes += [sql.SQL("{} numeric(15,2)").format(sql.Identifier(c)) for c in COLUNAS_VALOR]
    definicoes.append(sql.SQL("aliquota numeric(7,4)"))
    definicoes += [sql.SQL("{} timestamptz").format(sql.Identifier(c)) for c in COLUNAS_DATA_HORA]
    definicoes += [
        sql.SQL("abas jsonb NOT NULL"),
        sql.SQL("primeira_extracao_em timestamptz NOT NULL DEFAULT now()"),
        sql.SQL("extraido_em timestamptz NOT NULL DEFAULT now()"),
    ]
    return [
        sql.SQL("CREATE TABLE IF NOT EXISTS {} ({})").format(alvo, sql.SQL(", ").join(definicoes)),
        sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} (prestador_cnpj, numero_nfse)").format(
            sql.Identifier(f"{tabela}_prestador_numero"), alvo
        ),
        sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} (tomador_cnpj, data_emissao)").format(
            sql.Identifier(f"{tabela}_tomador_emissao"), alvo
        ),
    ]


def garantir_tabela(conexao, schema: str, tabela: str = TABELA_PADRAO) -> None:
    with conexao.cursor() as cursor:
        cursor.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        for comando in ddl(schema, tabela):
            cursor.execute(comando)


def chaves_a_revisitar(
    conexao,
    schema: str,
    chaves: Iterable[str],
    *,
    tabela: str = TABELA_PADRAO,
    revisitar_apos: timedelta = timedelta(hours=24),
    agora: datetime | None = None,
) -> set[str]:
    """Das chaves listadas, as que precisam abrir a tela "Visualizar".

    Notas novas sempre; notas já gravadas só se ainda não foram canceladas e
    a última leitura é mais antiga que ``revisitar_apos`` (o cancelamento
    aparece como evento na nota e a lista do portal não o mostra).
    """
    chaves = list(dict.fromkeys(chaves))
    if not chaves:
        return set()
    limite = (agora or datetime.now(timezone.utc)) - revisitar_apos
    with conexao.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                "SELECT chave_acesso FROM {} WHERE chave_acesso = ANY(%s) "
                "AND (situacao_nfse <> 'gerada' OR extraido_em >= %s)"
            ).format(sql.Identifier(schema, tabela)),
            (chaves, limite),
        )
        atualizadas = {linha[0] for linha in cursor.fetchall()}
    return set(chaves) - atualizadas


def _valor_coluna(coluna: str, valor: Any) -> Any:
    if coluna == "abas":
        return Json(valor, dumps=lambda o: json.dumps(o, ensure_ascii=False, default=str))
    return valor


def gravar(conexao, schema: str, linhas: list[dict[str, Any]], *, tabela: str = TABELA_PADRAO) -> int:
    if not linhas:
        return 0
    colunas = [sql.Identifier(c) for c in COLUNAS]
    atualizacoes = [
        sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(c)) for c in COLUNAS if c != "chave_acesso"
    ]
    atualizacoes.append(sql.SQL("extraido_em = now()"))
    comando = sql.SQL(
        "INSERT INTO {} ({}) VALUES %s ON CONFLICT (chave_acesso) DO UPDATE SET {}"
    ).format(sql.Identifier(schema, tabela), sql.SQL(", ").join(colunas), sql.SQL(", ").join(atualizacoes))
    valores = [tuple(_valor_coluna(c, linha.get(c)) for c in COLUNAS) for linha in linhas]
    with conexao.cursor() as cursor:
        execute_values(cursor, comando, valores, page_size=100)
    return len(linhas)


def credenciais_do_ambiente(ambiente: Mapping[str, str]) -> list[tuple[str, str]]:
    """``NFSE_NACIONAL_INSCRICOES`` (CPF/CNPJ separados por vírgula) e a senha.

    A senha vem de ``NFSE_NACIONAL_SENHA_<inscrição>`` quando existir, senão de
    ``NFSE_NACIONAL_SENHA``. Nada disso fica no Git: vai no ``.env`` do servidor.
    """
    inscricoes = [
        re.sub(r"\D", "", parte)
        for parte in (ambiente.get("NFSE_NACIONAL_INSCRICOES") or "").split(",")
        if re.sub(r"\D", "", parte)
    ]
    if not inscricoes:
        raise RuntimeError("Defina NFSE_NACIONAL_INSCRICOES (CPF/CNPJ de acesso ao Emissor Nacional).")
    credenciais = []
    for inscricao in inscricoes:
        senha = ambiente.get(f"NFSE_NACIONAL_SENHA_{inscricao}") or ambiente.get("NFSE_NACIONAL_SENHA")
        if not senha:
            raise RuntimeError(f"Senha do Emissor Nacional ausente para a inscrição final {inscricao[-4:]}.")
        credenciais.append((inscricao, senha))
    return credenciais


@dataclass
class ResumoNacional:
    inscricoes: int = 0
    listadas: int = 0
    lidas: int = 0
    gravadas: int = 0
    canceladas: int = 0
    falhas: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def sincronizar_recebidas(
    conexao,
    schema: str,
    credenciais: list[tuple[str, str]],
    inicio: date,
    fim: date,
    *,
    tabela: str = TABELA_PADRAO,
    revisitar_apos: timedelta = timedelta(hours=24),
    cliente_factory: Callable[[str, str], ClienteNfseNacional] | None = None,
) -> ResumoNacional:
    """Lista as NFS-e recebidas no período, lê as novas/pendentes e grava."""
    return _sincronizar(
        conexao, schema, credenciais, inicio, fim,
        listar=lambda cliente, ini, fi: cliente.listar_recebidas(ini, fi),
        tabela=tabela, revisitar_apos=revisitar_apos, cliente_factory=cliente_factory,
    )


def sincronizar_emitidas(
    conexao,
    schema: str,
    credenciais: list[tuple[str, str]],
    inicio: date,
    fim: date,
    *,
    tabela: str = TABELA_EMITIDAS,
    revisitar_apos: timedelta = timedelta(hours=24),
    cliente_factory: Callable[[str, str], ClienteNfseNacional] | None = None,
) -> ResumoNacional:
    """Lista as NFS-e emitidas pelas inscrições no período, lê e grava."""
    return _sincronizar(
        conexao, schema, credenciais, inicio, fim,
        listar=lambda cliente, ini, fi: cliente.listar_emitidas(ini, fi),
        tabela=tabela, revisitar_apos=revisitar_apos, cliente_factory=cliente_factory,
    )


def _sincronizar(
    conexao,
    schema: str,
    credenciais: list[tuple[str, str]],
    inicio: date,
    fim: date,
    *,
    listar: Callable[[ClienteNfseNacional, date, date], list],
    tabela: str,
    revisitar_apos: timedelta,
    cliente_factory: Callable[[str, str], ClienteNfseNacional] | None,
) -> ResumoNacional:
    fabrica = cliente_factory or (lambda inscricao, senha: ClienteNfseNacional(inscricao, senha))
    resumo = ResumoNacional()
    garantir_tabela(conexao, schema, tabela)
    conexao.commit()
    for inscricao, senha in credenciais:
        resumo.inscricoes += 1
        cliente = fabrica(inscricao, senha)
        cliente.login()
        listadas = {n.chave_acesso: n for n in listar(cliente, inicio, fim)}
        resumo.listadas += len(listadas)
        pendentes = chaves_a_revisitar(
            conexao, schema, listadas, tabela=tabela, revisitar_apos=revisitar_apos
        )
        logger.info(
            "Inscrição final %s: %d notas listadas, %d para ler.",
            inscricao[-4:], len(listadas), len(pendentes),
        )
        lote: list[dict[str, Any]] = []
        for chave in sorted(pendentes):
            try:
                secoes = cliente.visualizar(chave)
                linha = nota_para_linha(
                    chave, secoes, listada=listadas[chave], inscricao_consulta=inscricao
                )
            except Exception as erro:  # noqa: BLE001 - uma nota não derruba as demais
                logger.warning("Falha ao ler a NFS-e %s: %s", chave, erro)
                resumo.falhas.append(chave)
                continue
            resumo.lidas += 1
            resumo.canceladas += linha["situacao_nfse"] != "gerada"
            lote.append(linha)
            if len(lote) >= 50:
                resumo.gravadas += gravar(conexao, schema, lote, tabela=tabela)
                conexao.commit()
                lote = []
        resumo.gravadas += gravar(conexao, schema, lote, tabela=tabela)
        conexao.commit()
    return resumo
