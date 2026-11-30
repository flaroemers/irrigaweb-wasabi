"""Respostas em JSON ou XML (pelo cabeçalho Accept) e leitura de corpo JSON ou XML."""
import xml.etree.ElementTree as ET

from defusedxml.ElementTree import fromstring as xml_seguro
from flask import Response, jsonify, request

TIPOS = ["application/json", "application/xml"]


class ErroAPI(Exception):
    """Erro com código HTTP; vira resposta {"erro": ...} no formato pedido."""

    def __init__(self, status, mensagem):
        super().__init__(mensagem)
        self.status = status
        self.mensagem = mensagem


def quer_xml():
    return request.accept_mimetypes.best_match(TIPOS) == "application/xml"


def _para_xml(tag, valor):
    el = ET.Element(tag)
    if isinstance(valor, dict):
        for chave, v in valor.items():
            el.append(_para_xml(str(chave), v))
    elif isinstance(valor, (list, tuple)):
        for item in valor:
            el.append(_para_xml("item", item))
    elif valor is None:
        el.set("nulo", "true")
    elif isinstance(valor, bool):
        el.text = "true" if valor else "false"
    else:
        el.text = str(valor)
    return el


def responder(dados, status=200, raiz="resposta", headers=None):
    if quer_xml():
        corpo = ET.tostring(_para_xml(raiz, dados), encoding="unicode", xml_declaration=True)
        return Response(corpo, status, headers, mimetype="application/xml")
    resp = jsonify(dados)
    resp.status_code = status
    if headers:
        resp.headers.update(headers)
    return resp


def _converter_texto(texto):
    if texto is None:
        return None
    texto = texto.strip()
    if texto.lower() in ("true", "false"):
        return texto.lower() == "true"
    for conv in (int, float):
        try:
            return conv(texto)
        except ValueError:
            pass
    return texto


def _xml_para_dict(el):
    filhos = list(el)
    if not filhos:
        return None if el.get("nulo") == "true" else _converter_texto(el.text)
    if all(f.tag == "item" for f in filhos):
        return [_xml_para_dict(f) for f in filhos]
    return {f.tag: _xml_para_dict(f) for f in filhos}


def ler_corpo():
    """Lê o corpo como dict, aceitando JSON ou XML (entidades externas bloqueadas)."""
    tipo = (request.mimetype or "").lower()
    if tipo in ("application/xml", "text/xml"):
        texto = request.get_data(as_text=True)
        try:
            dados = _xml_para_dict(xml_seguro(texto))
        except Exception:
            raise ErroAPI(400, "XML inválido")
    elif tipo == "application/json":
        dados = request.get_json(silent=True)
        if dados is None:
            raise ErroAPI(400, "JSON inválido")
    else:
        raise ErroAPI(415, "use Content-Type application/json ou application/xml")
    if not isinstance(dados, dict):
        raise ErroAPI(400, "o corpo deve ser um objeto")
    return dados
