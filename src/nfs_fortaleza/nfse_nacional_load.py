"""Carga das NFS-e do Emissor Nacional no PostgreSQL.

* **Emitidas** pelas inscrições do grupo: entram na mesma tabela das emitidas
  do ISS Fortaleza (``nfse_xml``), no formato dela, para todas as telas do
  Receita Certa continuarem lendo um lugar só. A tela "Visualizar" raspada
  vai em ``xml_campos`` (o PDF é montado com ela) e ``arquivo_origem`` fica
  ``emissor_nacional/<chave>``. Nota que o ISS já trouxe (mesmo CNPJ do
  prestador + número) não entra de novo.
* **Recebidas**: tabela própria (``nfse_nacional_recebidas``), com as colunas
  que a fila do Contas a Pagar usa de ``nfse_xml_tomador`` e mais:

* ``chave_acesso`` (PK): identifica a nota no ambiente nacional;
* ``situacao_nfse``: gerada / cancelada / substituida (eventos da nota);
* ``abas``: tudo o que a tela "Visualizar" mostra, por aba e painel.

A gravação é idempotente: ``INSERT ... ON CONFLICT (chave_acesso) DO UPDATE``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Iterable, Mapping

from psycopg2 import sql
from psycopg2.extras import Json, execute_values

from nfs_fortaleza.nfse_nacional import (
    ClienteNfseNacional,
    nota_para_linha,
    numero_nfse_da_chave,
)

logger = logging.getLogger(__name__)

TABELA_PADRAO = "nfse_nacional_recebidas"
TABELA_EMITIDAS = "nfse_xml"
ORIGEM_NACIONAL = "emissor_nacional"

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


@dataclass
class ResumoEmitidas(ResumoNacional):
    ja_no_iss: int = 0


def identidade_da_chave(chave: str) -> tuple[str, str] | None:
    """CNPJ do prestador e número da NFS-e embutidos na chave de acesso."""
    numero = numero_nfse_da_chave(chave)
    inscricao = chave[9:23] if len(chave) == 50 else ""
    if not numero or not inscricao.isdigit():
        return None
    return inscricao, numero


def _texto(valor: Any) -> str | None:
    if valor is None:
        return None
    if isinstance(valor, datetime):
        return valor.isoformat()
    return str(valor)


def _aliquota(percentual: Decimal | None) -> str | None:
    """'2,00 %' do portal vira '0.0200', como no XML do ISS."""
    if percentual is None:
        return None
    return str((percentual / 100).quantize(Decimal("0.0001")))


def linha_para_nfse_xml(
    linha: dict[str, Any], *, baixado_em: datetime, load_id: str
) -> dict[str, Any]:
    """Nota lida no Emissor Nacional no formato de ``nfse_xml`` (ISS)."""
    chave = linha["chave_acesso"]
    documento = linha.get("tomador_cnpj") or ""
    competencia = linha.get("competencia_nfse")
    data_hora = linha.get("data_hora")
    situacao = linha.get("situacao_nfse") or "gerada"
    campos = {
        "origem": ORIGEM_NACIONAL,
        "chave_acesso": chave,
        "situacao_nfse": situacao,
        "chave_acesso_substituta": linha.get("chave_acesso_substituta"),
        "abas": linha.get("abas") or {},
    }
    registro: dict[str, Any] = {
        "numero_nfse": linha.get("numero_nfse"),
        "codigo_verificacao_nfse": None,
        "competencia_nfse": f"{competencia}-03:00" if competencia else None,
        "numero_rps": linha.get("numero_dps"),
        "serie_rps": linha.get("serie_dps"),
        "codigo_natureza_operacao": linha.get("codigo_natureza_operacao"),
        "prestador_cnpj": linha.get("prestador_cnpj"),
        "prestador_razao_social": linha.get("prestador_razao_social"),
        "prestador_nome_fantasia": linha.get("prestador_nome_fantasia"),
        "prestador_inscricao_municipal": linha.get("prestador_inscricao_municipal"),
        "prestador_endereco": linha.get("prestador_endereco"),
        "prestador_numero_endereco": linha.get("prestador_numero_endereco"),
        "prestador_complemento_endereco": linha.get("prestador_complemento_endereco"),
        "prestador_bairro": linha.get("prestador_bairro"),
        "prestador_cep": linha.get("prestador_cep"),
        "prestador_codigo_municipio": linha.get("prestador_codigo_municipio"),
        "prestador_uf": linha.get("prestador_uf"),
        "prestador_email": linha.get("prestador_email"),
        "prestador_telefone": linha.get("prestador_telefone"),
        "tomador_cpf": documento if len(documento) == 11 else None,
        "tomador_cnpj": documento if len(documento) == 14 else None,
        "tomador_indicador_cpf_cnpj": {11: "1", 14: "2"}.get(len(documento)),
        "tomador_razao_social": linha.get("tomador_razao_social"),
        "tomador_endereco": linha.get("tomador_endereco"),
        "tomador_numero_endereco": linha.get("tomador_numero_endereco"),
        "tomador_bairro": linha.get("tomador_bairro"),
        "tomador_cep": linha.get("tomador_cep"),
        "tomador_uf": linha.get("tomador_uf"),
        "tomador_email": linha.get("tomador_email"),
        "discriminacao": linha.get("discriminacao"),
        "codigo_item_lista_servico": linha.get("codigo_item_lista_servico"),
        "codigo_cnae": linha.get("codigo_cnae"),
        "codigo_tributacao": linha.get("codigo_tributacao"),
        "codigo_municipio_servico": linha.get("codigo_municipio_servico"),
        "iss_retido": linha.get("iss_retido"),
        "aliquota": _aliquota(linha.get("aliquota")),
        "cancelamento_codigo": None if situacao == "gerada" else situacao.upper(),
        "cancelamento_data_hora": _texto(linha.get("cancelamento_data_hora")),
        "motivo_cancelamento_nfse": linha.get("motivo_cancelamento_nfse"),
        "competencia_consulta": (
            competencia[:7].replace("-", "")
            if competencia
            else data_hora.strftime("%Y%m") if data_hora else None
        ),
        "arquivo_origem": f"{ORIGEM_NACIONAL}/{chave}",
        "xml_campos": json.dumps(campos, ensure_ascii=False, sort_keys=True, default=str),
        "xml_documento": None,
        "row_hash": hashlib.sha256(f"{ORIGEM_NACIONAL}:{chave}".encode()).hexdigest(),
        "indice_documento_xml": None,
        "data_hora": data_hora,
        "baixado_em": baixado_em,
        "_dlt_load_id": load_id,
        "_dlt_id": secrets.token_urlsafe(10)[:14],
    }
    for coluna in (
        "valor_servicos", "valor_deducoes", "valor_pis", "valor_cofins", "valor_inss",
        "valor_ir", "valor_csll", "outras_retencoes", "valor_iss", "valor_iss_retido",
        "base_calculo", "desconto_incondicionado", "desconto_condicionado",
        "valor_liquido_nfse",
    ):
        registro[coluna] = _texto(linha.get(coluna))
    return registro


def notas_ja_gravadas(
    conexao,
    schema: str,
    identidades: Iterable[tuple[str, str]],
    *,
    tabela: str = TABELA_EMITIDAS,
) -> dict[tuple[str, str], tuple[str | None, str | None, datetime | None]]:
    """(CNPJ, número) -> (arquivo_origem, cancelamento_codigo, baixado_em)."""
    identidades = list(dict.fromkeys(identidades))
    if not identidades:
        return {}
    with conexao.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                "SELECT regexp_replace(prestador_cnpj, '\\D', '', 'g'), "
                "ltrim(numero_nfse, '0'), arquivo_origem, cancelamento_codigo, baixado_em "
                "FROM {} WHERE regexp_replace(prestador_cnpj, '\\D', '', 'g') = ANY(%s) "
                "AND ltrim(numero_nfse, '0') = ANY(%s)"
            ).format(sql.Identifier(schema, tabela)),
            (
                sorted({cnpj for cnpj, _ in identidades}),
                sorted({numero for _, numero in identidades}),
            ),
        )
        gravadas = {}
        for cnpj, numero, origem, cancelamento, baixado_em in cursor.fetchall():
            gravadas[(cnpj, numero or "0")] = (origem, cancelamento, baixado_em)
    return {i: gravadas[i] for i in identidades if i in gravadas}


def nacionais_ja_gravadas(
    conexao, schema: str, chaves: Iterable[str], *, tabela: str = TABELA_EMITIDAS
) -> dict[str, tuple[str | None, datetime | None]]:
    """Chave -> (cancelamento_codigo, baixado_em) das já lidas do Nacional."""
    origens = [f"{ORIGEM_NACIONAL}/{chave}" for chave in chaves]
    if not origens:
        return {}
    prefixo = len(ORIGEM_NACIONAL) + 1
    with conexao.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                "SELECT arquivo_origem, cancelamento_codigo, baixado_em "
                "FROM {} WHERE arquivo_origem = ANY(%s)"
            ).format(sql.Identifier(schema, tabela)),
            (origens,),
        )
        return {origem[prefixo:]: (canc, baixado) for origem, canc, baixado in cursor.fetchall()}


def gravar_nfse_xml(
    conexao, schema: str, registros: list[dict[str, Any]], *, tabela: str = TABELA_EMITIDAS
) -> int:
    """Substitui as linhas da mesma chave (row_hash) e grava as novas."""
    if not registros:
        return 0
    colunas = list(registros[0])
    alvo = sql.Identifier(schema, tabela)
    with conexao.cursor() as cursor:
        cursor.execute(
            sql.SQL("DELETE FROM {} WHERE row_hash = ANY(%s)").format(alvo),
            ([r["row_hash"] for r in registros],),
        )
        execute_values(
            cursor,
            sql.SQL("INSERT INTO {} ({}) VALUES %s").format(
                alvo, sql.SQL(", ").join(sql.Identifier(c) for c in colunas)
            ),
            [tuple(r[c] for c in colunas) for r in registros],
            page_size=100,
        )
    return len(registros)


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
    agora: datetime | None = None,
) -> ResumoEmitidas:
    """Lista as NFS-e emitidas pelas inscrições e grava as que faltam em ``nfse_xml``.

    Pula a nota que o ISS Fortaleza já trouxe (mesmo CNPJ + número) e, das
    já lidas do Nacional, as canceladas e as lidas há menos de
    ``revisitar_apos`` (a releitura capta cancelamentos).
    """
    fabrica = cliente_factory or (lambda inscricao, senha: ClienteNfseNacional(inscricao, senha))
    momento = agora or datetime.now(timezone.utc)
    load_id = f"{ORIGEM_NACIONAL}-{momento.timestamp():.6f}"
    resumo = ResumoEmitidas()
    for inscricao, senha in credenciais:
        resumo.inscricoes += 1
        cliente = fabrica(inscricao, senha)
        cliente.login()
        listadas = {n.chave_acesso: n for n in cliente.listar_emitidas(inicio, fim)}
        resumo.listadas += len(listadas)
        identidades = {
            chave: identidade
            for chave in listadas
            if (identidade := identidade_da_chave(chave)) is not None
        }
        gravadas = notas_ja_gravadas(conexao, schema, identidades.values(), tabela=tabela)
        nacionais = nacionais_ja_gravadas(conexao, schema, listadas, tabela=tabela)
        conexao.commit()
        pendentes = []
        ja_no_iss = 0
        for chave in sorted(listadas):
            origem = gravadas.get(identidades.get(chave), (None,))[0]
            if origem is not None and not origem.startswith(f"{ORIGEM_NACIONAL}/"):
                ja_no_iss += 1
                continue
            if chave in nacionais:
                cancelamento, baixado_em = nacionais[chave]
                if cancelamento or (baixado_em and baixado_em >= momento - revisitar_apos):
                    continue
            pendentes.append(chave)
        resumo.ja_no_iss += ja_no_iss
        logger.info(
            "Inscrição final %s: %d emitidas listadas, %d já no ISS, %d para ler.",
            inscricao[-4:], len(listadas), ja_no_iss, len(pendentes),
        )
        lote: list[dict[str, Any]] = []
        for chave in pendentes:
            try:
                linha = nota_para_linha(
                    chave, cliente.visualizar(chave), listada=listadas[chave], inscricao_consulta=inscricao
                )
            except Exception as erro:  # noqa: BLE001 - uma nota não derruba as demais
                logger.warning("Falha ao ler a NFS-e %s: %s", chave, erro)
                resumo.falhas.append(chave)
                continue
            resumo.lidas += 1
            resumo.canceladas += linha["situacao_nfse"] != "gerada"
            lote.append(linha_para_nfse_xml(linha, baixado_em=momento, load_id=load_id))
            if len(lote) >= 50:
                resumo.gravadas += gravar_nfse_xml(conexao, schema, lote, tabela=tabela)
                conexao.commit()
                lote = []
        resumo.gravadas += gravar_nfse_xml(conexao, schema, lote, tabela=tabela)
        conexao.commit()
    return resumo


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
