"""NFS-e recebidas do Emissor Nacional, com HTML fictício na estrutura do portal."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from nfs_fortaleza import nfse_nacional_load as carga
from nfs_fortaleza.nfse_nacional import (
    ClienteNfseNacional,
    ErroLoginNfseNacional,
    NotaListada,
    endereco,
    janelas,
    nota_para_linha,
    numero_nfse_da_chave,
    parse_lista_recebidas,
    parse_visualizacao,
    tem_proxima_pagina,
)

# cMun(7) + amb(1) + tpInsc(1) + CNPJ(14) + nNFSe(13) + AAMM(4) + cód(9) + DV(1)
CHAVE = "2304400" + "2" + "2" + "11222333000181" + "0000000000042" + "2612" + "123456789" + "0"
CHAVE_SUBST = CHAVE[:-1] + "9"


def _campo(rotulo, valor, moeda=False, pct=False):
    if moeda:
        corpo = (
            '<div class="input-group"><span class="input-group-addon">R$</span>'
            f'<span class="form-control-static texto numero"> {valor} </span></div>'
        )
    elif pct:
        corpo = (
            f'<div class="input-group"><span class="form-control-static texto numero"> {valor} </span>'
            '<span class="input-group-addon">%</span></div>'
        )
    else:
        corpo = f'<span class="form-control-static texto">{valor}</span>'
    return (
        f'<div class="col-md-6"><div class="form-group"><label class="control-label">'
        f"<span>{rotulo}</span></label>{corpo}</div> </div>"
    )


def _painel(titulo, *campos):
    return (
        f'<div class="panel panel-default panelExterno"><h3 class="panel-title">{titulo}</h3>'
        f'<div class="panel-body"><div class="row">{"".join(campos)}</div></div></div>'
    )


def _evento(titulo, *campos):
    return (
        '<div class="pnlSujeito semi-aberto sujeito"><h3 class="panel-title">'
        f'<i class="fa fa-angle-up"></i>{titulo} </h3><div class="panel-body">'
        f'<div class="row">{"".join(campos)}</div></div></div>'
    )


def _visualizar(retencao="2 - Retido pelo Tomador", eventos=""):
    cabecalho = _painel(
        "Identificação da NFS-e",
        _campo("Chave de acesso", CHAVE),
        _campo("Data de geração", "08/12/2026 às 11:11:04-03:00"),
        _campo("Versão", "1.01"),
    ) + _painel(
        "Identificação do DPS",
        _campo("Número", "12"),
        _campo("Série", "70000"),
        _campo("Data de emissão", "08/12/2026 às 10:00:00-03:00"),
        _campo("Versão", "1.01"),
    )
    nfse = _painel(
        "Emitente",
        _campo("Razão Social", "EMPRESA TESTE LTDA"),
        _campo("CNPJ", "11.222.333/0001-81"),
        _campo("Inscrição Municipal", " - "),
        _campo("Situação Perante o Simples Nacional", "Não Optante"),
        _campo(
            "Endereço do Estabelecimento/Domicílio",
            "RUA TESTE , 100 , SALA 2 , Bairro CENTRO , CEP 60000000 , Fortaleza/CE",
        ),
        _campo("Telefone", "(85)0000-0000"),
        _campo("Email", "contato@empresa.teste"),
    ) + _painel(
        "Tributação Municipal",
        _campo("Tributação do ISSQN", "1 - Operação Tributável"),
        _campo("Município de Incidência", "Fortaleza/CE"),
        _campo("Valor do Serviço", "1.000,00", moeda=True),
        _campo("Desconto incondicionado", "10,00", moeda=True),
        _campo("Total Deduções/Reduções", "0,00", moeda=True),
        _campo("Base de Cálculo", "990,00", moeda=True),
        _campo("Alíquota", "5,00", pct=True),
        _campo("Valor do ISSQN", "49,50", moeda=True),
        _campo("Retenção", retencao),
    ) + _painel("Outras Informações", _campo("Situação da NFS-e", "100 - NFS-e Gerada"))
    pessoas = _painel(
        "Tomador",
        _campo("CNPJ", "11.444.777/0001-61"),
        _campo("Nome/Razão Social", "HOSPITAL TESTE LTDA"),
        _campo(
            "Endereço do Estabelecimento/Domicílio",
            "AV TESTE , 531 , Bairro MEIRELES , CEP 60115280 , Fortaleza/CE",
        ),
        _campo("Email", "financeiro@hospital.teste"),
    )
    servicos = _painel(
        "Serviço Prestado",
        _campo("Município", "Fortaleza/CE"),
        _campo("Código de Tributação Nacional", "040301 - Hospitais e congêneres."),
        _campo("Código de Tributação Municipal", "008 - Atividades de atenção ambulatorial"),
        _campo("Item da NBS correspondente ao serviço prestado", "123012100 - Serviços de clínica médica"),
        _campo("Descrição do serviço", "Plantões médicos &amp; sobreaviso"),
    )
    tributos = _painel(
        "Tributação Federal",
        _campo("IRRF", "R$ 15,00"),
        _campo("Contribuições Sociais - Retidas", "R$ 46,50"),
        _campo("Contribuição Previdenciária - Retida", "R$ 0,00"),
    ) + _painel("Total dos tributos", _campo("Federal", "R$ 71,82"))
    return (
        "<html><head><script>var x='<h3 class=\"panel-title\">lixo</h3>';</script></head><body>"
        f"{cabecalho}"
        '<ul class="nav nav-tabs"><li><a data-toggle="tab" href="#nfse">NFS-e</a></li></ul>'
        '<div class="tab-content">'
        f'<div id="nfse" class="tab-pane fade in active">{nfse}</div>'
        f'<div id="pessoas" class="tab-pane">{pessoas}</div>'
        f'<div id="servicos" class="tab-pane fade">{servicos}</div>'
        f'<div id="tributacao" class="tab-pane fade">{tributos}</div>'
        f"</div>{eventos}</body></html>"
    )


def _visualizar_layout_novo(retencao="2 - Retido pelo Tomador", eventos=""):
    """Tela "Visualizar" no layout do portal desde 09/12/2026 (abas Pessoas, Serviço e Valores)."""
    cabecalho = _painel(
        "Informações da NFS-e",
        _campo("Chave de acesso", CHAVE),
        _campo("Município Emissor", "Fortaleza/CE"),
        _campo("Número", "42"),
        _campo("Situação", "100 - NFS-e Gerada"),
        _campo("Emitente", "1 - Prestador"),
        _campo("Data de geração", "09/12/2026 às 07:43:57-00:00"),
    ) + _painel(
        "Informações da DPS",
        _campo("Número", "12"),
        _campo("Série", "1"),
        _campo("Data de emissão", "09/12/2026 às 07:43:57-00:00"),
        _campo("Versão", "1.01"),
    )
    pessoas = _painel(
        "Prestador/Fornecedor",
        _campo("CNPJ", "11.222.333/0001-81"),
        _campo("Razão Social", "EMPRESA TESTE LTDA"),
        _campo("Inscrição Municipal", "1234567"),
        _campo("Situação Perante o Simples Nacional", "Não Optante"),
        _campo(
            "Endereço do Estabelecimento/Domicílio",
            "RUA TESTE , 100 /SALA 2 , Bairro CENTRO , CEP 60000000 , Fortaleza/CE",
        ),
        _campo("Telefone", "(85)0000-0000"),
        _campo("Email", "contato@empresa.teste"),
    ) + _painel(
        "Tomador/Adquirente",
        _campo("CNPJ", "11.444.777/0001-61"),
        _campo("Nome/Razão Social", "HOSPITAL TESTE LTDA"),
        _campo(
            "Endereço do Estabelecimento/Domicílio",
            "AV TESTE , 531 , Bairro MEIRELES , CEP 60115280 , Fortaleza/CE",
        ),
        _campo("Email", "financeiro@hospital.teste"),
    )
    servicos = _painel(
        "Serviço Prestado",
        _campo("País", "Brasil"),
        _campo("Município", "Fortaleza/CE"),
        _campo("Código de Tributação Nacional", "141001 - LAVANDERIAS"),
        _campo("Código de Tributação Municipal", "001 - LAVANDERIAS"),
        _campo("Item da NBS correspondente ao serviço prestado", "126019000 - SERVIÇOS DE LAVANDERIA"),
        _campo("Descrição do serviço", "Higienização de enxoval"),
    ) + _painel("Informações Complementares", _campo("Informações complementares", "-"))
    valores = _painel(
        "ISSQN",
        _campo("Tributação do ISSQN", "1 - Operação Tributável"),
        _campo("Município de Incidência", "Fortaleza/CE"),
        _campo("Valor do Serviço", "R$ 1.000,00"),
        _campo("Desconto incondicionado", "R$ 10,00"),
        _campo("Total Ajustes BC ISSQN", "R$ 0,00"),
        _campo("Base de Cálculo", "R$ 990,00"),
        _campo("Alíquota", "5,00 %"),
        _campo("Valor do ISSQN", "R$ 49,50"),
        _campo("Retenção", retencao),
    ) + _painel(
        "IBS/CBS",
        _campo("Alíquota CBS", "0,90 %"),
        _campo("Valor CBS Total", "R$ 8,46"),
    ) + _painel(
        "Outros Tributos",
        _campo("IRRF", "R$ 15,00"),
        _campo("Contribuições Sociais - Retidas", "R$ 46,50"),
        _campo("Contribuição Previdenciária - Retida", "R$ 0,00"),
    ) + _painel(
        "Valores totais da NFS-e",
        _campo("Valor Líquido", "R$ 879,00"),
        _campo("Valor total NFS-e", "R$ 879,00"),
    ) + _painel("Total dos tributos", _campo("Federal", "R$ 61,50"))
    return (
        f"<html><body>{cabecalho}"
        '<ul class="nav nav-tabs"><li><a data-toggle="tab" href="#pessoas">Pessoas</a></li></ul>'
        '<div class="tab-content">'
        f'<div id="pessoas" class="tab-pane fade in active">{pessoas}</div>'
        f'<div id="servicos" class="tab-pane fade">{servicos}</div>'
        f'<div id="valores" class="tab-pane fade">{valores}</div>'
        f"</div>{eventos}</body></html>"
    )


def _lista(chaves, proxima=None):
    linhas = "".join(
        f'<tr data-chave="x{i}"><td class="td-datahora"> 08/12/26 11:11 </td>'
        '<td class="td-texto-grande"><div><img title="Prestador" />'
        f'<span class="cnpj">11222333000181</span> - EMPRESA TESTE LTDA </div></td>'
        '<td class="td-competencia" style="text-align:center;"> 12/2026 </td>'
        '<td class="td-valor"> 1.000,00 </td>'
        '<td class="td-situacao"><img src="/x/tb-gerada.svg" title="NFS-e Gerada"></img></td>'
        f'<td class="td-opcoes"><a href="/EmissorNacional/Notas/Visualizar/Index/{c}">Visualizar</a>'
        f'<a href="/EmissorNacional/Notas/Download/NFSe/{c}">XML</a></td></tr>'
        for i, c in enumerate(chaves)
    )
    paginacao = (
        f'<a href="/EmissorNacional/Notas/Recebidas?pg={proxima}&amp;executar=1">{proxima}</a>'
        if proxima
        else ""
    )
    return f"<table><tbody>{linhas}</tbody></table>{paginacao}"


LISTADA = NotaListada(CHAVE, "08/12/26 11:11", "11222333000181", "EMPRESA TESTE LTDA", "12/2026", Decimal("1000.00"), "NFS-e Gerada")


# ---------------------------------------------------------------- parsers


def test_visualizacao_separa_abas_paineis_e_ignora_scripts():
    secoes = parse_visualizacao(_visualizar())

    assert set(secoes) == {"cabecalho", "nfse", "pessoas", "servicos", "tributacao", "valores", "eventos"}
    assert secoes["cabecalho"]["Identificação da NFS-e"]["Chave de acesso"] == CHAVE
    assert secoes["cabecalho"]["Identificação do DPS"]["Versão"] == "1.01"
    assert secoes["nfse"]["Tributação Municipal"]["Valor do Serviço"] == "R$ 1.000,00"
    assert secoes["pessoas"]["Tomador"]["CNPJ"] == "11.444.777/0001-61"
    assert secoes["servicos"]["Serviço Prestado"]["Descrição do serviço"] == "Plantões médicos & sobreaviso"
    assert secoes["tributacao"]["Tributação Federal"]["IRRF"] == "R$ 15,00"
    assert "lixo" not in str(secoes)
    assert secoes["eventos"] == []


def test_visualizacao_sem_abas_falha():
    with pytest.raises(ValueError, match="abas"):
        parse_visualizacao("<html><body>Erro</body></html>")


def test_nota_mapeia_colunas_do_contas_a_pagar():
    linha = nota_para_linha(CHAVE, parse_visualizacao(_visualizar()), listada=LISTADA, inscricao_consulta="11444777000161")

    assert linha["numero_nfse"] == "42"
    assert linha["numero_dps"] == "12"
    assert linha["competencia_nfse"] == "2026-12-01"
    assert linha["data_emissao"].isoformat() == "2026-12-08T10:00:00-03:00"
    assert linha["data_hora"].isoformat() == "2026-12-08T11:11:04-03:00"
    assert linha["prestador_cnpj"] == "11222333000181"
    assert linha["prestador_inscricao_municipal"] is None
    assert (linha["prestador_endereco"], linha["prestador_numero_endereco"], linha["prestador_complemento_endereco"]) == ("RUA TESTE", "100", "SALA 2")
    assert (linha["prestador_bairro"], linha["prestador_cep"], linha["prestador_municipio"], linha["prestador_uf"]) == ("CENTRO", "60000000", "Fortaleza", "CE")
    assert linha["prestador_codigo_municipio"] == "2304400"
    assert linha["tomador_cnpj"] == "11444777000161"
    assert linha["tomador_numero_endereco"] == "531"
    assert linha["codigo_item_lista_servico"] == "040301"
    assert linha["codigo_tributacao"] == "008 - Atividades de atenção ambulatorial"
    assert linha["codigo_nbs"] == "123012100"
    assert linha["codigo_natureza_operacao"] == "1"
    assert linha["aliquota"] == Decimal("5.00")
    assert linha["iss_retido"] == "1"
    assert linha["valor_iss_retido"] == Decimal("49.50")
    assert linha["valor_csll"] == Decimal("46.50")
    # 1000 - 10 (desconto) - 49,50 (ISS retido) - 15 (IRRF) - 46,50 (CSRF)
    assert linha["valor_liquido_nfse"] == Decimal("879.00")
    assert linha["situacao_nfse"] == "gerada"
    assert linha["abas"]["servicos"]["Serviço Prestado"]["Município"] == "Fortaleza/CE"


def test_layout_novo_do_portal_mapeia_as_mesmas_colunas():
    # Em 09/12/2026 o portal trocou as abas: NFS-e/Outros Tributos viraram
    # "Valores" e os painéis mudaram de nome. As colunas não podem ficar vazias.
    secoes = parse_visualizacao(_visualizar_layout_novo())
    linha = nota_para_linha(CHAVE, secoes, listada=LISTADA, inscricao_consulta="11444777000161")

    assert set(secoes) >= {"cabecalho", "pessoas", "servicos", "valores", "eventos"}
    assert linha["numero_dps"] == "12"
    assert linha["serie_dps"] == "1"
    assert linha["data_emissao"].isoformat() == "2026-12-09T07:43:57+00:00"
    assert linha["data_hora"].isoformat() == "2026-12-09T07:43:57+00:00"
    assert linha["prestador_cnpj"] == "11222333000181"
    assert linha["prestador_razao_social"] == "EMPRESA TESTE LTDA"
    assert linha["prestador_inscricao_municipal"] == "1234567"
    assert linha["prestador_codigo_municipio"] == "2304400"
    assert linha["prestador_simples_nacional"] == "Não Optante"
    assert linha["tomador_cnpj"] == "11444777000161"
    assert linha["tomador_razao_social"] == "HOSPITAL TESTE LTDA"
    assert linha["tomador_numero_endereco"] == "531"
    assert linha["discriminacao"] == "Higienização de enxoval"
    assert linha["codigo_item_lista_servico"] == "141001"
    assert linha["codigo_nbs"] == "126019000"
    assert linha["codigo_natureza_operacao"] == "1"
    assert linha["municipio_incidencia"] == "Fortaleza/CE"
    assert linha["valor_servicos"] == Decimal("1000.00")
    assert linha["base_calculo"] == Decimal("990.00")
    assert linha["aliquota"] == Decimal("5.00")
    assert linha["valor_iss"] == Decimal("49.50")
    assert linha["iss_retido"] == "1"
    assert linha["valor_ir"] == Decimal("15.00")
    assert linha["valor_csll"] == Decimal("46.50")
    # Mesmo cálculo do layout anterior, e igual ao "Valor Líquido" do portal.
    assert linha["valor_liquido_nfse"] == Decimal("879.00")
    assert linha["situacao_nfse"] == "gerada"


def test_layout_novo_com_iss_nao_retido_e_cancelamento():
    eventos = _evento(
        "Evento de Cancelamento de NFS-e",
        _campo("Data do Evento", "27/11/2026 às 08:51:37-00:00"),
        _campo("Justificativa", "Serviço não prestado."),
    )
    linha = nota_para_linha(
        CHAVE, parse_visualizacao(_visualizar_layout_novo(retencao="1 - Não Retido", eventos=eventos))
    )

    assert linha["iss_retido"] == "2"
    assert linha["valor_liquido_nfse"] == Decimal("928.50")
    assert linha["situacao_nfse"] == "cancelada"
    assert linha["motivo_cancelamento_nfse"] == "Serviço não prestado."
    assert "Evento de Cancelamento de NFS-e" not in linha["abas"]["valores"]


def test_iss_nao_retido_nao_entra_no_liquido():
    linha = nota_para_linha(CHAVE, parse_visualizacao(_visualizar(retencao="1 - Não Retido")))

    assert linha["iss_retido"] == "2"
    assert linha["valor_iss_retido"] == Decimal("0")
    assert linha["valor_liquido_nfse"] == Decimal("928.50")
    assert linha["competencia_nfse"] is None


def test_evento_de_cancelamento_define_situacao():
    eventos = _evento(
        "Evento de Cancelamento de NFS-e",
        _campo("Data do Evento", "16/11/2026 às 18:23:24-03:00"),
        _campo("Justificativa", "Erro na emissão"),
    )
    linha = nota_para_linha(CHAVE, parse_visualizacao(_visualizar(eventos=eventos)))

    assert linha["situacao_nfse"] == "cancelada"
    assert linha["cancelamento_data_hora"].isoformat() == "2026-11-16T18:23:24-03:00"
    assert linha["motivo_cancelamento_nfse"] == "Erro na emissão"
    # O painel de evento fica fora das abas e não contamina "Outros Tributos".
    assert "Evento de Cancelamento de NFS-e" not in linha["abas"]["tributacao"]


def test_cancelamento_por_substituicao_guarda_chave_substituta():
    eventos = _evento(
        "Evento de Cancelamento de NFS-e por Substituição",
        _campo("Chave de Acesso da NFS-e substituta.", CHAVE_SUBST),
    )
    linha = nota_para_linha(CHAVE, parse_visualizacao(_visualizar(eventos=eventos)))

    assert linha["situacao_nfse"] == "substituida"
    assert linha["chave_acesso_substituta"] == CHAVE_SUBST


def test_lista_recebidas_e_paginacao():
    html = _lista([CHAVE, CHAVE_SUBST], proxima=2)
    notas = parse_lista_recebidas(html)

    assert [n.chave_acesso for n in notas] == [CHAVE, CHAVE_SUBST]
    assert notas[0] == NotaListada(CHAVE, "08/12/26 11:11", "11222333000181", "EMPRESA TESTE LTDA", "12/2026", Decimal("1000.00"), "NFS-e Gerada")
    assert tem_proxima_pagina(html, 1)
    assert not tem_proxima_pagina(_lista([CHAVE]), 1)


def test_numero_da_chave_e_endereco_sem_partes():
    assert numero_nfse_da_chave(CHAVE) == "42"
    assert numero_nfse_da_chave("123") is None
    assert endereco(" - ").logradouro is None
    assert endereco("RUA A , 10 , Bairro B , CEP 1 , Caucaia/CE").complemento is None


def test_janelas_respeitam_limite_do_portal():
    assert list(janelas(date(2026, 11, 1), date(2026, 12, 15))) == [
        (date(2026, 11, 1), date(2026, 11, 30)),
        (date(2026, 12, 1), date(2026, 12, 15)),
    ]
    with pytest.raises(ValueError):
        list(janelas(date(2026, 12, 2), date(2026, 12, 1)))


# ---------------------------------------------------------------- cliente


def _resposta(texto, url="https://portal.teste/EmissorNacional/Dashboard", status=200):
    resposta = MagicMock(text=texto, url=url, status_code=status)
    resposta.raise_for_status.return_value = None
    return resposta


LOGIN_HTML = '<form><input name="Senha" type="password" /><input name="__RequestVerificationToken" type="hidden" value="tok123" /></form>'


def _cliente(session):
    return ClienteNfseNacional("11444777000161", "senha-teste", base_url="https://portal.teste/EmissorNacional", pausa_segundos=0, session=session)


def test_login_envia_token_e_senha_sem_expor_no_repr():
    session = MagicMock(headers={})
    session.get.return_value = _resposta(LOGIN_HTML, url="https://portal.teste/EmissorNacional/Login")
    session.post.return_value = _resposta("<html>Dashboard</html>")
    cliente = _cliente(session)

    cliente.login()

    dados = session.post.call_args.kwargs["data"]
    assert dados == {"Inscricao": "11444777000161", "Senha": "senha-teste", "__RequestVerificationToken": "tok123"}
    assert "senha-teste" not in repr(cliente)


def test_login_recusado_nao_mostra_a_senha():
    session = MagicMock(headers={})
    session.get.return_value = _resposta(LOGIN_HTML, url="https://portal.teste/EmissorNacional/Login")
    session.post.return_value = _resposta(
        LOGIN_HTML + '<div class="validation-summary-errors">Usuário ou senha inválidos</div>',
        url="https://portal.teste/EmissorNacional/Login",
    )

    with pytest.raises(ErroLoginNfseNacional) as erro:
        _cliente(session).login()
    assert "senha-teste" not in str(erro.value)
    assert "0161" in str(erro.value)


def test_listar_percorre_paginas_e_refaz_login_quando_sessao_expira():
    session = MagicMock(headers={})
    expirada = _resposta(LOGIN_HTML, url="https://portal.teste/EmissorNacional/Login")
    session.get.side_effect = [
        _resposta(_lista([CHAVE], proxima=2)),
        expirada,  # página 2 cai no login
        _resposta(LOGIN_HTML, url="https://portal.teste/EmissorNacional/Login"),  # GET do login
        _resposta(_lista([CHAVE_SUBST])),
    ]
    session.post.return_value = _resposta("<html>Dashboard</html>")

    notas = _cliente(session).listar_recebidas(date(2026, 12, 1), date(2026, 12, 8))

    assert [n.chave_acesso for n in notas] == [CHAVE, CHAVE_SUBST]
    params = [c.kwargs.get("params") for c in session.get.call_args_list]
    assert params[0]["pg"] == 1 and params[3]["pg"] == 2
    assert params[0]["datainicio"] == "01/12/2026" and params[0]["datafim"] == "08/12/2026"
    session.post.assert_called_once()


def test_visualizar_valida_chave():
    with pytest.raises(ValueError):
        _cliente(MagicMock(headers={})).visualizar("123")


# ---------------------------------------------------------------- carga


def test_credenciais_do_ambiente():
    ambiente = {
        "NFSE_NACIONAL_INSCRICOES": "11.444.777/0001-61, 11222333000181",
        "NFSE_NACIONAL_SENHA": "comum",
        "NFSE_NACIONAL_SENHA_11222333000181": "especifica",
    }
    assert carga.credenciais_do_ambiente(ambiente) == [("11444777000161", "comum"), ("11222333000181", "especifica")]
    with pytest.raises(RuntimeError, match="INSCRICOES"):
        carga.credenciais_do_ambiente({})
    with pytest.raises(RuntimeError) as erro:
        carga.credenciais_do_ambiente({"NFSE_NACIONAL_INSCRICOES": "11444777000161"})
    assert "0161" in str(erro.value)


def test_chaves_a_revisitar_so_novas_ou_geradas_antigas():
    conexao = MagicMock()
    cursor = conexao.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = [(CHAVE,)]

    pendentes = carga.chaves_a_revisitar(conexao, "api_prontocardio", [CHAVE, CHAVE_SUBST, CHAVE], revisitar_apos=timedelta(hours=24))

    assert pendentes == {CHAVE_SUBST}
    chaves, _limite = cursor.execute.call_args.args[1]
    assert chaves == [CHAVE, CHAVE_SUBST]
    assert carga.chaves_a_revisitar(conexao, "api_prontocardio", []) == set()


def test_gravar_faz_upsert_de_todas_as_colunas():
    conexao = MagicMock()
    linha = nota_para_linha(CHAVE, parse_visualizacao(_visualizar()), listada=LISTADA)
    with patch.object(carga, "execute_values") as execute_values:
        assert carga.gravar(conexao, "api_prontocardio", [linha]) == 1
    valores = execute_values.call_args.args[2]
    assert len(valores[0]) == len(carga.COLUNAS)
    assert valores[0][0] == CHAVE
    assert carga.gravar(conexao, "api_prontocardio", []) == 0


def test_sincronizar_le_so_pendentes_e_isola_falhas():
    cliente = MagicMock()
    cliente.listar_recebidas.return_value = [LISTADA, NotaListada(CHAVE_SUBST, None, None, None, None, None, None)]
    cliente.visualizar.side_effect = lambda chave: (
        parse_visualizacao(_visualizar()) if chave == CHAVE else (_ for _ in ()).throw(RuntimeError("timeout"))
    )
    conexao = MagicMock()
    with (
        patch.object(carga, "garantir_tabela"),
        patch.object(carga, "chaves_a_revisitar", return_value={CHAVE, CHAVE_SUBST}),
        patch.object(carga, "gravar", side_effect=lambda _c, _s, linhas, tabela: len(linhas)) as gravar,
    ):
        resumo = carga.sincronizar_recebidas(
            conexao, "api_prontocardio", [("11444777000161", "x")], date(2026, 12, 1), date(2026, 12, 8),
            cliente_factory=lambda inscricao, senha: cliente,
        )

    cliente.login.assert_called_once()
    assert resumo.as_dict() == {"inscricoes": 1, "listadas": 2, "lidas": 1, "gravadas": 1, "canceladas": 0, "falhas": [CHAVE_SUBST]}
    gravada = gravar.call_args_list[0].args[2][0]
    assert gravada["inscricao_consulta"] == "11444777000161"
    assert gravada["competencia_nfse"] == "2026-12-01"


# ---------------------------------------------------------------- emitidas

# Nas emitidas o portal usa 50 caracteres alfanuméricos no link "Visualizar".
CHAVE_EMITIDA = CHAVE[:45] + "AB" + CHAVE[47:]


def _lista_emitidas(chaves):
    linhas = "".join(
        f'<tr data-chave="cifrada{i}" data-situacao="P100_GERADA" data-valor="150,00">'
        '<td class="td-data"> 29/12/26 </td>'
        '<td class="td-competencia" style="text-align:center;"> 12/2026 </td>'
        '<td class="td-texto-grande"><div><img title="Tomador" src="/EmissorNacional/img/tb-tomador.svg" />'
        '<span class="cnpj">111.222.333-44</span> - PACIENTE FICTICIO </div></td>'
        '<td class="td-center"> - </td><td class="td-valor"> 150,00 </td>'
        '<td class="td-situacao"><img src="/EmissorNacional/img/tb-gerada.svg" title="NFS-e emitida"></td>'
        '<td class="td-opcoes"><div class="list-group menu-content">'
        f'<a href="/EmissorNacional/Notas/Visualizar/Index/{c}" class="list-group-item">V</a>'
        '<button class="list-group-item btnCancelar">C</button></div></td></tr>'
        for i, c in enumerate(chaves)
    )
    return f"<table><tbody>{linhas}</tbody></table>"


def test_lista_emitidas_com_chave_alfanumerica_e_coluna_td_data():
    notas = parse_lista_recebidas(_lista_emitidas([CHAVE_EMITIDA]))

    assert notas == [
        NotaListada(
            CHAVE_EMITIDA, "29/12/26", "11122233344", "PACIENTE FICTICIO", "12/2026", Decimal("150.00"), "NFS-e emitida"
        )
    ]


def test_numero_da_nfse_com_chave_alfanumerica():
    assert numero_nfse_da_chave(CHAVE_EMITIDA) == "42"
    assert numero_nfse_da_chave("X" * 50) is None


def test_numero_vem_do_cabecalho_quando_a_chave_nao_tem_o_numero():
    chave = "A" * 50
    linha = nota_para_linha(chave, parse_visualizacao(_visualizar_layout_novo()))

    assert linha["numero_nfse"] == "42"
    assert linha["chave_acesso"] == chave


def test_visualizar_aceita_chave_alfanumerica():
    session = MagicMock(headers={})
    session.get.return_value = _resposta(_visualizar_layout_novo())

    secoes = _cliente(session).visualizar(CHAVE_EMITIDA)

    assert session.get.call_args.args[0].endswith(f"/Notas/Visualizar/Index/{CHAVE_EMITIDA}")
    assert secoes["cabecalho"]["Informações da NFS-e"]["Número"] == "42"
    with pytest.raises(ValueError):
        _cliente(session).visualizar(CHAVE_EMITIDA[:-1] + "-")


def test_listar_emitidas_usa_a_lista_de_emitidas():
    session = MagicMock(headers={})
    session.get.return_value = _resposta(_lista_emitidas([CHAVE_EMITIDA]))

    notas = _cliente(session).listar_emitidas(date(2026, 12, 24), date(2026, 12, 30))

    assert [n.chave_acesso for n in notas] == [CHAVE_EMITIDA]
    assert session.get.call_args.args[0].endswith("/Notas/Emitidas")


CHAVE_NO_ISS = CHAVE[:23] + "0000000000043" + CHAVE[36:]
AGORA = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)


def _cliente_emitidas(*chaves):
    cliente = MagicMock()
    cliente.listar_emitidas.return_value = [
        NotaListada(c, "29/12/26", None, None, "12/2026", Decimal("150.00"), None) for c in chaves
    ]
    cliente.visualizar.return_value = parse_visualizacao(_visualizar_layout_novo())
    return cliente


def _sincronizar_emitidas(cliente, gravadas=None, nacionais=None):
    with (
        patch.object(carga, "notas_ja_gravadas", return_value=gravadas or {}) as ja_gravadas,
        patch.object(carga, "nacionais_ja_gravadas", return_value=nacionais or {}),
        patch.object(carga, "gravar_nfse_xml", side_effect=lambda _c, _s, regs, tabela: len(regs)) as gravar,
        patch.object(carga, "garantir_tabela") as garantir,
    ):
        resumo = carga.sincronizar_emitidas(
            MagicMock(), "api_prontocardio", [("11222333000181", "x")], date(2026, 12, 24), date(2026, 12, 30),
            cliente_factory=lambda inscricao, senha: cliente, agora=AGORA,
        )
    garantir.assert_not_called()
    return resumo, gravar, ja_gravadas


def test_sincronizar_emitidas_grava_em_nfse_xml_no_formato_do_iss():
    cliente = _cliente_emitidas(CHAVE_EMITIDA)

    resumo, gravar, ja_gravadas = _sincronizar_emitidas(cliente)

    cliente.listar_recebidas.assert_not_called()
    assert list(ja_gravadas.call_args.args[2]) == [("11222333000181", "42")]
    assert gravar.call_args.kwargs["tabela"] == "nfse_xml"
    assert resumo.gravadas == 1
    registro = gravar.call_args.args[2][0]
    assert registro["arquivo_origem"] == f"emissor_nacional/{CHAVE_EMITIDA}"
    assert registro["row_hash"] == hashlib.sha256(f"emissor_nacional:{CHAVE_EMITIDA}".encode()).hexdigest()
    assert registro["numero_nfse"] == "42"
    assert registro["codigo_verificacao_nfse"] is None
    assert registro["competencia_nfse"] == "2026-12-01-03:00"
    assert registro["competencia_consulta"] == "202612"
    assert registro["baixado_em"] == AGORA
    assert len(registro["_dlt_id"]) == 14
    campos = json.loads(registro["xml_campos"])
    assert campos["origem"] == "emissor_nacional"
    assert campos["chave_acesso"] == CHAVE_EMITIDA
    assert campos["situacao_nfse"] == "gerada"
    assert campos["abas"]


def test_linha_para_nfse_xml_converte_formatos():
    linha = {
        "chave_acesso": CHAVE_EMITIDA,
        "numero_nfse": "42",
        "situacao_nfse": "cancelada",
        "tomador_cnpj": "11122233344",
        "aliquota": Decimal("2.00"),
        "valor_servicos": Decimal("150.00"),
        "iss_retido": "2",
        "competencia_nfse": None,
        "data_hora": datetime(2026, 12, 29, 10, tzinfo=timezone.utc),
        "abas": {"nfse": {}},
    }

    registro = carga.linha_para_nfse_xml(linha, baixado_em=AGORA, load_id="x")

    assert registro["aliquota"] == "0.0200"
    assert registro["valor_servicos"] == "150.00"
    assert registro["tomador_cpf"] == "11122233344"
    assert registro["tomador_cnpj"] is None
    assert registro["tomador_indicador_cpf_cnpj"] == "1"
    assert registro["cancelamento_codigo"] == "CANCELADA"
    assert registro["competencia_nfse"] is None
    assert registro["competencia_consulta"] == "202612"

    linha["tomador_cnpj"] = "11222333000181"
    registro = carga.linha_para_nfse_xml(linha, baixado_em=AGORA, load_id="x")
    assert registro["tomador_cpf"] is None
    assert registro["tomador_cnpj"] == "11222333000181"


def test_sincronizar_emitidas_pula_nota_que_o_iss_ja_trouxe():
    cliente = _cliente_emitidas(CHAVE_EMITIDA, CHAVE_NO_ISS)
    gravadas = {("11222333000181", "43"): ("nfse_123.xml", None, AGORA - timedelta(days=3))}

    resumo, gravar, _ = _sincronizar_emitidas(cliente, gravadas=gravadas)

    assert [c.args[0] for c in cliente.visualizar.call_args_list] == [CHAVE_EMITIDA]
    assert resumo.ja_no_iss == 1
    assert resumo.gravadas == 1


def test_sincronizar_emitidas_relê_so_a_nacional_antiga_e_nao_cancelada():
    recente, antiga, cancelada = CHAVE_EMITIDA, CHAVE_NO_ISS, CHAVE_SUBST
    cliente = _cliente_emitidas(recente, antiga, cancelada)
    nacionais = {
        recente: (None, AGORA - timedelta(hours=2)),
        antiga: (None, AGORA - timedelta(days=2)),
        cancelada: ("CANCELADA", AGORA - timedelta(days=2)),
    }

    _sincronizar_emitidas(cliente, nacionais=nacionais)

    assert [c.args[0] for c in cliente.visualizar.call_args_list] == [antiga]


def test_gravar_nfse_xml_apaga_pela_row_hash_e_insere():
    conexao = MagicMock()
    cursor = conexao.cursor.return_value.__enter__.return_value
    registros = [{"row_hash": "h1", "numero_nfse": "1"}, {"row_hash": "h2", "numero_nfse": "2"}]

    with patch.object(carga, "execute_values") as inserir:
        assert carga.gravar_nfse_xml(conexao, "api_prontocardio", registros) == 2

    assert cursor.execute.call_args.args[1] == (["h1", "h2"],)
    assert inserir.call_args.args[2] == [("h1", "1"), ("h2", "2")]
    assert carga.gravar_nfse_xml(conexao, "api_prontocardio", []) == 0
