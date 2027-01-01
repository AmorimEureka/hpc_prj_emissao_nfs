"""NFS-e RECEBIDAS e EMITIDAS do Emissor Nacional (www.nfse.gov.br/EmissorNacional).

Com a migração de Fortaleza para o ambiente nacional, as notas de serviços
tomados deixam de sair no ISS Fortaleza. No Emissor Nacional o download do
XML/DANFSe exige captcha, mas a tela "Visualizar" de cada nota traz todos os
dados em HTML, nas abas "NFS-e", "Pessoas", "Serviço" e "Outros Tributos".

Este módulo:

* faz login com CPF/CNPJ + senha (formulário com token anti-forgery, sem captcha);
* percorre as listas "NFS-e Recebidas" e "NFS-e Emitidas" por período (o
  portal aceita até 30 dias);
* lê cada nota em ``/Notas/Visualizar/Index/<chave de acesso>``;
* converte a página em ``{secao: {painel: {rotulo: valor}}}`` e mapeia para as
  mesmas colunas que a fila do Contas a Pagar usa de ``nfse_xml_tomador``.

Credenciais nunca são registradas em log.
"""

from __future__ import annotations

import html as html_lib
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Iterator

import requests

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://www.nfse.gov.br/EmissorNacional"
JANELA_MAXIMA_DIAS = 30

SECOES_ABAS = {
    "pessoas": "Pessoas",
    "servicos": "Serviço",
    "valores": "Valores",
    # Layout até 08/12/2026.
    "nfse": "NFS-e",
    "tributacao": "Outros Tributos",
}

_RE_TOKEN = re.compile(
    r'name="__RequestVerificationToken"\s+type="hidden"\s+value="([^"]+)"'
)
# Nas recebidas a chave tem 50 dígitos; nas emitidas o portal usa 50
# caracteres alfanuméricos (o número da NFS-e continua nas posições 24–36).
_RE_CHAVE = re.compile(r"/Notas/Visualizar/Index/([0-9A-Za-z]{50})")
_RE_CHAVE_VALIDA = re.compile(r"[0-9A-Za-z]{50}")
_RE_TAG = re.compile(r"<[^>]+>")
_RE_ESPACOS = re.compile(r"\s+")
_RE_SCRIPT = re.compile(r"<script\b.*?</script>", re.S | re.I)
_RE_CAMPO = re.compile(
    r'<h3 class="panel-title">(?P<painel>.*?)</h3>'
    r'|<label class="control-label"><span>(?P<rotulo>.*?)</span></label>'
    r"(?P<valor>.*?)</div>",
    re.S,
)
_RE_ABA = re.compile(r'<div id="(?P<id>\w+)" class="tab-pane')
_RE_DATA_HORA = re.compile(
    r"(\d{2})/(\d{2})/(\d{4})(?:\s+às\s+(\d{2}):(\d{2}):(\d{2})([+-]\d{2}:\d{2})?)?"
)


class ErroLoginNfseNacional(RuntimeError):
    """Login recusado pelo portal (credencial inválida, bloqueio, etc.)."""


class SessaoExpiradaNfseNacional(RuntimeError):
    """O portal devolveu a tela de login no meio da extração."""


# --------------------------------------------------------------------------
# Utilitários de texto/valores
# --------------------------------------------------------------------------


def texto(fragmento: str) -> str:
    """Texto visível de um trecho HTML, com espaços normalizados."""
    sem_tags = _RE_TAG.sub(" ", fragmento or "")
    return _RE_ESPACOS.sub(" ", html_lib.unescape(sem_tags)).strip()


def vazio(valor: str | None) -> bool:
    return valor is None or valor.strip() in ("", "-")


def digitos(valor: str | None) -> str | None:
    if vazio(valor):
        return None
    return re.sub(r"\D", "", valor) or None


def dinheiro(valor: str | None) -> Decimal | None:
    """Converte 'R$ 1.234,56' / '1.234,56' em Decimal."""
    if vazio(valor):
        return None
    limpo = re.sub(r"[^\d,.-]", "", valor).replace(".", "").replace(",", ".")
    if not limpo or limpo in ("-", "."):
        return None
    try:
        return Decimal(limpo)
    except InvalidOperation:
        return None


def percentual(valor: str | None) -> Decimal | None:
    """Converte '5,00 %' em Decimal('5.00')."""
    return dinheiro(valor)


def data_hora(valor: str | None) -> datetime | None:
    """'08/12/2026 às 11:11:04-03:00' -> datetime com fuso; '01/12/2026' -> 00:00."""
    if vazio(valor):
        return None
    m = _RE_DATA_HORA.search(valor)
    if not m:
        return None
    dia, mes, ano, hh, mi, ss, fuso = m.groups()
    iso = f"{ano}-{mes}-{dia}T{hh or '00'}:{mi or '00'}:{ss or '00'}{fuso or ''}"
    return datetime.fromisoformat(iso)


def codigo_de(valor: str | None) -> str | None:
    """'1 - Operação Tributável' -> '1'; '040301 - Hospitais' -> '040301'."""
    if vazio(valor):
        return None
    return valor.split(" - ", 1)[0].strip() or None


def numero_nfse_da_chave(chave: str) -> str | None:
    """Número da NFS-e embutido na chave de acesso nacional (50 dígitos).

    Leiaute: cMunEmi(7) + ambGer(1) + tpInsc(1) + inscrição(14) + nNFSe(13)
    + AAMM(4) + código numérico(9) + DV(1).
    """
    if not chave or len(chave) != 50 or not chave[23:36].isdigit():
        return None
    return str(int(chave[23:36]))


@dataclass(frozen=True)
class Endereco:
    logradouro: str | None = None
    numero: str | None = None
    complemento: str | None = None
    bairro: str | None = None
    cep: str | None = None
    municipio: str | None = None
    uf: str | None = None


def endereco(valor: str | None) -> Endereco:
    """'RUA X , 1900 , SALA 2 , Bairro MEIRELES , CEP 60160041 , Fortaleza/CE'."""
    if vazio(valor):
        return Endereco()
    partes = [p.strip() for p in valor.split(" , ")]
    bairro = cep = municipio = uf = None
    resto: list[str] = []
    for i, parte in enumerate(partes):
        if parte.startswith("Bairro "):
            bairro = parte[len("Bairro "):].strip() or None
        elif parte.startswith("CEP "):
            cep = digitos(parte)
        elif "/" in parte and i == len(partes) - 1:
            municipio, _, uf = parte.rpartition("/")
            municipio = municipio.strip() or None
            uf = uf.strip() or None
        else:
            resto.append(parte)
    logradouro = resto[0] if resto else None
    numero = resto[1] if len(resto) > 1 else None
    complemento = " , ".join(resto[2:]) or None
    return Endereco(logradouro, numero, complemento, bairro, cep, municipio, uf)


# --------------------------------------------------------------------------
# Parsers
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class NotaListada:
    chave_acesso: str
    data_geracao: str | None
    emitente_documento: str | None
    emitente_nome: str | None
    competencia: str | None  # MM/AAAA, como na lista
    valor_servico: Decimal | None
    situacao_lista: str | None


def parse_lista_recebidas(html: str) -> list[NotaListada]:
    """Linhas das tabelas "NFS-e Recebidas" e "NFS-e Emitidas".

    Nas emitidas a coluna de data é ``td-data`` e a pessoa da linha é o
    tomador (fica em ``emitente_documento``/``emitente_nome``).
    """
    notas: list[NotaListada] = []
    for linha in re.split(r"<tr\s+data-chave=", html)[1:]:
        linha = linha.split("</tr>", 1)[0]
        chave = _RE_CHAVE.search(linha)
        if not chave:
            continue
        celulas = dict(
            re.findall(r'<td class="(td-[\w-]+)"[^>]*>(.*?)</td>', linha, re.S)
        )
        emitente = celulas.get("td-texto-grande", "")
        documento = re.search(r'<span class="cnpj">\s*([^<]*)</span>', emitente)
        nome = texto(emitente)
        if documento:
            nome = nome.split(documento.group(1).strip(), 1)[-1].lstrip(" -")
        situacao = re.search(r'title="([^"]*)"', celulas.get("td-situacao", ""))
        notas.append(
            NotaListada(
                chave_acesso=chave.group(1),
                data_geracao=texto(
                    celulas.get("td-datahora") or celulas.get("td-data") or ""
                )
                or None,
                emitente_documento=digitos(documento.group(1)) if documento else None,
                emitente_nome=nome or None,
                competencia=texto(celulas.get("td-competencia", "")) or None,
                valor_servico=dinheiro(texto(celulas.get("td-valor", ""))),
                situacao_lista=situacao.group(1) if situacao else None,
            )
        )
    return notas


def tem_proxima_pagina(html: str, pagina: int) -> bool:
    return f"pg={pagina + 1}&" in html.replace("&amp;", "&")


def _campos(segmento: str) -> dict[str, dict[str, str]]:
    paineis: dict[str, dict[str, str]] = {}
    painel = "Geral"
    for m in _RE_CAMPO.finditer(segmento):
        if m.group("painel") is not None:
            painel = texto(m.group("painel")) or "Geral"
            paineis.setdefault(painel, {})
            continue
        rotulo = texto(m.group("rotulo"))
        valor = texto(m.group("valor"))
        destino = paineis.setdefault(painel, {})
        chave, n = rotulo, 2
        while chave in destino:  # rótulo repetido no mesmo painel
            chave, n = f"{rotulo} ({n})", n + 1
        destino[chave] = valor
    return {k: v for k, v in paineis.items() if v}


def _eventos(segmento: str) -> list[dict[str, Any]]:
    eventos = []
    for bloco in segmento.split('class="pnlSujeito')[1:]:
        campos = _campos(bloco)
        for titulo, valores in campos.items():
            eventos.append({"evento": titulo, "campos": valores})
    return eventos


def parse_visualizacao(html: str) -> dict[str, Any]:
    """Página "Visualizar" -> seções com painéis e pares rótulo/valor.

    Retorna ``{"cabecalho": {...}, "pessoas": {...}, "servicos": {...},
    "valores": {...}, "eventos": [...]}`` (layout desde 09/12/2026) ou, no
    layout anterior, as abas ``nfse`` e ``tributacao`` no lugar de ``valores``.
    """
    corpo = _RE_SCRIPT.sub("", html[html.find("<body"):] if "<body" in html else html)
    inicio_abas = corpo.find('class="tab-content"')
    if inicio_abas < 0:
        raise ValueError("Página de visualização sem as abas da NFS-e.")
    inicio_eventos = corpo.find('class="pnlSujeito', inicio_abas)
    fim_abas = inicio_eventos if inicio_eventos >= 0 else len(corpo)

    secoes: dict[str, Any] = {"cabecalho": _campos(corpo[:inicio_abas])}
    abas = corpo[inicio_abas:fim_abas]
    marcas = list(_RE_ABA.finditer(abas))
    for i, marca in enumerate(marcas):
        fim = marcas[i + 1].start() if i + 1 < len(marcas) else len(abas)
        secoes[marca.group("id")] = _campos(abas[marca.end():fim])
    for aba in SECOES_ABAS:
        secoes.setdefault(aba, {})
    secoes["eventos"] = _eventos(corpo[inicio_eventos:]) if inicio_eventos >= 0 else []
    return secoes


# --------------------------------------------------------------------------
# Mapeamento para as colunas do Contas a Pagar
# --------------------------------------------------------------------------


def _valor(secoes: dict, secao: str, painel: str, rotulo: str) -> str | None:
    valor = secoes.get(secao, {}).get(painel, {}).get(rotulo)
    return None if vazio(valor) else valor


# Onde cada grupo de campos fica na tela "Visualizar". O portal trocou o
# layout em 09/12/2026: o primeiro local de cada tupla é o layout novo e o
# seguinte, o de antes (notas já gravadas continuam com as abas antigas).
LOCAIS = {
    "dps": (("cabecalho", "Informações da DPS"), ("cabecalho", "Identificação do DPS")),
    "nfse": (("cabecalho", "Informações da NFS-e"), ("cabecalho", "Identificação da NFS-e")),
    "tomador": (("pessoas", "Tomador/Adquirente"), ("pessoas", "Tomador")),
    "issqn": (("valores", "ISSQN"), ("nfse", "Tributação Municipal")),
    "federal": (("valores", "Outros Tributos"), ("tributacao", "Tributação Federal")),
    "servico": (("servicos", "Serviço Prestado"),),
}


def _local_do_prestador(secoes: dict) -> tuple[str, str]:
    """Painel do prestador: o próprio ou, no layout antigo, o do emitente."""
    pessoas = secoes.get("pessoas", {})
    if pessoas.get("Prestador/Fornecedor"):
        return "pessoas", "Prestador/Fornecedor"
    if pessoas.get("Prestador"):
        return "pessoas", "Prestador"
    return "nfse", "Emitente"


def _situacao(eventos: list[dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
    for evento in eventos:
        titulo = evento["evento"].lower()
        if "cancelamento" in titulo:
            return ("substituida" if "substitui" in titulo else "cancelada"), evento
    return "gerada", None


def nota_para_linha(
    chave_acesso: str,
    secoes: dict[str, Any],
    *,
    listada: NotaListada | None = None,
    inscricao_consulta: str | None = None,
) -> dict[str, Any]:
    """Linha da tabela de destino, com os nomes de coluna de ``nfse_xml_tomador``."""

    prest_local = _local_do_prestador(secoes)

    def v(grupo: str, *rotulos: str) -> str | None:
        locais = (prest_local,) if grupo == "prestador" else LOCAIS[grupo]
        for secao, painel in locais:
            for rotulo in rotulos:
                valor = _valor(secoes, secao, painel, rotulo)
                if valor is not None:
                    return valor
        return None

    emitente_prestador = prest_local[1] == "Emitente" or codigo_de(v("nfse", "Emitente")) == "1"
    end_prest = endereco(v("prestador", "Endereço do Estabelecimento/Domicílio"))
    end_tom = endereco(v("tomador", "Endereço do Estabelecimento/Domicílio"))

    valor_servicos = dinheiro(v("issqn", "Valor do Serviço"))
    desconto = dinheiro(v("issqn", "Desconto incondicionado"))
    valor_iss = dinheiro(v("issqn", "Valor do ISSQN"))
    retencao = v("issqn", "Retenção") or ""
    iss_retido = codigo_de(retencao) in ("2", "3")  # tomador / intermediário
    valor_iss_retido = (valor_iss or Decimal("0")) if iss_retido else Decimal("0")
    valor_ir = dinheiro(v("federal", "IRRF")) or Decimal("0")
    # PIS/COFINS/CSLL retidos vêm somados (CSRF); ficam no campo da CSLL,
    # como no XML do ISS Fortaleza e na leitura do DANFSe da API.
    valor_csll = dinheiro(v("federal", "Contribuições Sociais - Retidas")) or Decimal("0")
    valor_inss = dinheiro(v("federal", "Contribuição Previdenciária - Retida")) or Decimal("0")
    valor_liquido = None
    if valor_servicos is not None:
        valor_liquido = (
            valor_servicos
            - (desconto or Decimal("0"))
            - valor_iss_retido
            - valor_ir
            - valor_csll
            - valor_inss
        )

    situacao, evento = _situacao(secoes.get("eventos", []))
    evento_campos = (evento or {}).get("campos", {})

    competencia = None
    if listada and listada.competencia and re.fullmatch(r"\d{2}/\d{4}", listada.competencia):
        mes, ano = listada.competencia.split("/")
        competencia = f"{ano}-{mes}-01"

    cod_trib_nac = v("servico", "Código de Tributação Nacional")
    cod_trib_mun = v("servico", "Código de Tributação Municipal")

    return {
        "chave_acesso": chave_acesso,
        "inscricao_consulta": inscricao_consulta,
        "situacao_nfse": situacao,
        "numero_nfse": numero_nfse_da_chave(chave_acesso)
        or digitos(v("nfse", "Número"))
        or digitos(v("issqn", "Número da NFS-e")),
        "codigo_verificacao_nfse": None,
        "numero_dps": v("dps", "Número"),
        "serie_dps": v("dps", "Série"),
        "competencia_nfse": competencia,
        "data_emissao": data_hora(v("dps", "Data de emissão")),
        "data_hora": data_hora(v("nfse", "Data de geração")),
        "codigo_natureza_operacao": codigo_de(v("issqn", "Tributação do ISSQN")),
        "prestador_cnpj": digitos(v("prestador", "CNPJ", "CPF")),
        "prestador_razao_social": v("prestador", "Razão Social", "Nome/Razão Social"),
        "prestador_nome_fantasia": v("prestador", "Nome Fantasia"),
        "prestador_inscricao_municipal": v("prestador", "Inscrição Municipal"),
        "prestador_endereco": end_prest.logradouro,
        "prestador_numero_endereco": end_prest.numero,
        "prestador_complemento_endereco": end_prest.complemento,
        "prestador_bairro": end_prest.bairro,
        "prestador_cep": end_prest.cep,
        "prestador_municipio": end_prest.municipio,
        "prestador_codigo_municipio": chave_acesso[:7] if emitente_prestador else None,
        "prestador_uf": end_prest.uf,
        "prestador_email": v("prestador", "Email"),
        "prestador_telefone": v("prestador", "Telefone"),
        "prestador_simples_nacional": v("prestador", "Situação Perante o Simples Nacional"),
        "tomador_cnpj": digitos(v("tomador", "CNPJ", "CPF")),
        "tomador_razao_social": v("tomador", "Nome/Razão Social", "Razão Social"),
        "tomador_endereco": end_tom.logradouro,
        "tomador_numero_endereco": end_tom.numero,
        "tomador_bairro": end_tom.bairro,
        "tomador_cep": end_tom.cep,
        "tomador_uf": end_tom.uf,
        "tomador_email": v("tomador", "Email"),
        "discriminacao": v("servico", "Descrição do serviço"),
        "codigo_item_lista_servico": codigo_de(cod_trib_nac),
        "codigo_cnae": None,
        "codigo_tributacao": cod_trib_mun or cod_trib_nac,
        "codigo_nbs": codigo_de(v("servico", "Item da NBS correspondente ao serviço prestado")),
        "codigo_municipio_servico": v("servico", "Município"),
        "municipio_incidencia": v("issqn", "Município de Incidência"),
        "valor_servicos": valor_servicos,
        "valor_deducoes": dinheiro(v("issqn", "Total Deduções/Reduções", "Total Ajustes BC ISSQN"))
        or Decimal("0"),
        "valor_pis": Decimal("0"),
        "valor_cofins": Decimal("0"),
        "valor_inss": valor_inss,
        "valor_ir": valor_ir,
        "valor_csll": valor_csll,
        "outras_retencoes": Decimal("0"),
        "iss_retido": "1" if iss_retido else "2",
        "valor_iss": valor_iss,
        "valor_iss_retido": valor_iss_retido,
        "base_calculo": dinheiro(v("issqn", "Base de Cálculo")),
        "aliquota": percentual(v("issqn", "Alíquota")),
        "desconto_incondicionado": desconto or Decimal("0"),
        "desconto_condicionado": Decimal("0"),
        "valor_liquido_nfse": valor_liquido,
        "cancelamento_data_hora": data_hora(evento_campos.get("Data do Evento")),
        "motivo_cancelamento_nfse": None
        if vazio(evento_campos.get("Justificativa"))
        else evento_campos.get("Justificativa"),
        "chave_acesso_substituta": digitos(
            evento_campos.get("Chave de Acesso da NFS-e substituta.")
        ),
        "abas": secoes,
    }


# --------------------------------------------------------------------------
# Cliente HTTP
# --------------------------------------------------------------------------


def janelas(inicio: date, fim: date, dias: int = JANELA_MAXIMA_DIAS) -> Iterator[tuple[date, date]]:
    """Quebra o período em janelas aceitas pelo portal (até ``dias`` dias)."""
    if fim < inicio:
        raise ValueError("Data final anterior à inicial.")
    atual = inicio
    while atual <= fim:
        limite = min(fim, atual + timedelta(days=dias - 1))
        yield atual, limite
        atual = limite + timedelta(days=1)


@dataclass
class ClienteNfseNacional:
    inscricao: str
    senha: str = field(repr=False)
    base_url: str = DEFAULT_BASE_URL
    timeout: int = 60
    pausa_segundos: float = 0.3
    session: requests.Session = field(default_factory=requests.Session, repr=False)

    def __post_init__(self) -> None:
        self.session.headers.setdefault("User-Agent", "Mozilla/5.0 (Airflow NFS-e)")

    def _url(self, caminho: str) -> str:
        return self.base_url.rstrip("/") + "/" + caminho.lstrip("/")

    @staticmethod
    def _eh_tela_login(resposta: requests.Response) -> bool:
        return resposta.url.rstrip("/").endswith("/Login") or 'name="Senha"' in resposta.text

    def login(self) -> None:
        pagina = self.session.get(self._url("Login"), timeout=self.timeout)
        pagina.raise_for_status()
        token = _RE_TOKEN.search(pagina.text)
        if not token:
            raise ErroLoginNfseNacional("Token do formulário de login não encontrado.")
        resposta = self.session.post(
            self._url("Login"),
            data={
                "Inscricao": self.inscricao,
                "Senha": self.senha,
                "__RequestVerificationToken": token.group(1),
            },
            timeout=self.timeout,
        )
        resposta.raise_for_status()
        if self._eh_tela_login(resposta):
            erro = re.search(
                r'class="[^"]*validation-summary-errors[^"]*"[^>]*>(.*?)</div>',
                resposta.text,
                re.S,
            )
            motivo = texto(erro.group(1)) if erro else "portal manteve a tela de login"
            raise ErroLoginNfseNacional(
                f"Login recusado para a inscrição final {self.inscricao[-4:]}: {motivo}"
            )
        logger.info("Login no Emissor Nacional (inscrição final %s).", self.inscricao[-4:])

    def _get(self, caminho: str, **params: Any) -> str:
        for tentativa in (1, 2):
            resposta = self.session.get(self._url(caminho), params=params or None, timeout=self.timeout)
            if resposta.status_code == 200 and not self._eh_tela_login(resposta):
                return resposta.text
            if tentativa == 1 and (resposta.status_code in (401, 403) or self._eh_tela_login(resposta)):
                logger.info("Sessão do Emissor Nacional expirou; refazendo login.")
                self.login()
                continue
            resposta.raise_for_status()
        raise SessaoExpiradaNfseNacional(f"Não foi possível abrir {caminho}.")

    def listar_recebidas(self, inicio: date, fim: date) -> list[NotaListada]:
        return self._listar("Notas/Recebidas", inicio, fim)

    def listar_emitidas(self, inicio: date, fim: date) -> list[NotaListada]:
        return self._listar("Notas/Emitidas", inicio, fim)

    def _listar(self, caminho: str, inicio: date, fim: date) -> list[NotaListada]:
        notas: dict[str, NotaListada] = {}
        for ini, fi in janelas(inicio, fim):
            pagina = 1
            while True:
                html = self._get(
                    caminho,
                    pg=pagina,
                    executar=1,
                    busca="",
                    datainicio=ini.strftime("%d/%m/%Y"),
                    datafim=fi.strftime("%d/%m/%Y"),
                )
                linhas = parse_lista_recebidas(html)
                novas = [n for n in linhas if n.chave_acesso not in notas]
                for nota in novas:
                    notas[nota.chave_acesso] = nota
                if not novas or not tem_proxima_pagina(html, pagina):
                    break
                pagina += 1
                time.sleep(self.pausa_segundos)
        return list(notas.values())

    def visualizar(self, chave_acesso: str) -> dict[str, Any]:
        if not _RE_CHAVE_VALIDA.fullmatch(chave_acesso or ""):
            raise ValueError("Chave de acesso deve ter 50 caracteres alfanuméricos.")
        html = self._get(f"Notas/Visualizar/Index/{chave_acesso}")
        time.sleep(self.pausa_segundos)
        return parse_visualizacao(html)
