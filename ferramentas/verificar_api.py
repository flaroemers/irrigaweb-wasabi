"""Roda os cenários de teste contra a API e grava as evidências em JSON.

Uso (só biblioteca padrão):
    python ferramentas/verificar_api.py                      # http://localhost:5000
    python ferramentas/verificar_api.py https://sua-url-publica

Se a API exigir tokens, defina TOKEN_OPERADOR e TOKEN_SIMULADOR no ambiente.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:5000").rstrip("/") + "/api/v1"
TOKEN_OP = os.environ.get("TOKEN_OPERADOR", "")
TOKEN_SIM = os.environ.get("TOKEN_SIMULADOR", "")
SAIDA = Path(__file__).resolve().parent.parent / "evidencias" / "verificacao-api.json"

resultados = []


def chamar(metodo, caminho, corpo=None, tipo="application/json", aceitar="application/json", token=""):
    dados = None
    if corpo is not None:
        dados = corpo.encode() if isinstance(corpo, str) else json.dumps(corpo).encode()
    req = urllib.request.Request(BASE + caminho, data=dados, method=metodo)
    req.add_header("Accept", aceitar)
    if dados is not None:
        req.add_header("Content-Type", tipo)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            status, headers, texto = r.status, dict(r.headers), r.read().decode()
    except urllib.error.HTTPError as e:
        status, headers, texto = e.code, dict(e.headers), e.read().decode()
    try:
        conteudo = json.loads(texto)
    except ValueError:
        conteudo = texto
    return status, headers, conteudo


def caso(nome, metodo, caminho, esperado, **kw):
    status, headers, conteudo = chamar(metodo, caminho, **kw)
    ok = status in (esperado if isinstance(esperado, tuple) else (esperado,))
    resultados.append({
        "caso": nome, "requisicao": f"{metodo} {caminho}", "esperado": esperado, "obtido": status,
        "ok": ok, "location": headers.get("Location"), "content_type": headers.get("Content-Type"),
        "resposta": conteudo,
    })
    print(f"[{'OK ' if ok else 'ERRO'}] {nome}: {status}")
    return status, headers, conteudo


INICIAL = {}


def restaurar_referencia():
    """Os testes enviam comandos de referência; ao final, volta a referência que o operador deixou."""
    ref = INICIAL.get("referencia_aplicada_c")
    if ref is None:
        return
    for _ in range(35):                      # espera o simulador tratar os comandos ainda pendentes
        if chamar("GET", "/controladores/1/comandos?estado=pendente")[2].get("total") == 0:
            break
        time.sleep(1)
    if chamar("GET", "/controladores/1")[2].get("referencia_aplicada_c") == ref:
        return
    _, _, cmd = chamar("POST", "/controladores/1/comandos",
                       {"tipo": "definir_referencia_termica", "parametros": {"referencia_c": int(ref)}},
                       token=TOKEN_OP)
    for _ in range(20):
        time.sleep(1)
        if chamar("GET", f"/comandos/{cmd['id']}")[2].get("estado") != "pendente":
            break
    print(f"      referência restaurada para {ref:g} °C")


def main():
    caso("Saúde da API e do banco", "GET", "/health", 200)
    caso("Consulta do controlador por chave", "GET", "/controladores/1", 200)
    INICIAL.update(resultados[-1]["resposta"])
    caso("Controlador inexistente", "GET", "/controladores/99", 404)
    caso("Comando inexistente", "GET", "/comandos/999999", 404)

    cmd = {"tipo": "definir_referencia_termica", "parametros": {"referencia_c": 13}}
    _, _, criado = caso("Envio de comando: referência 13 °C", "POST", "/controladores/1/comandos", 201,
                        corpo=cmd, token=TOKEN_OP)
    caso("Referência fora da faixa (30 °C)", "POST", "/controladores/1/comandos", 400,
         corpo={**cmd, "parametros": {"referencia_c": 30}}, token=TOKEN_OP)
    caso("Referência no limite superior (25 °C)", "POST", "/controladores/1/comandos", 201,
         corpo={**cmd, "parametros": {"referencia_c": 25}}, token=TOKEN_OP)
    caso("Referência fracionária (13,5 °C)", "POST", "/controladores/1/comandos", 400,
         corpo={**cmd, "parametros": {"referencia_c": 13.5}}, token=TOKEN_OP)
    caso("Tipo de conteúdo não suportado", "POST", "/controladores/1/comandos", 415,
         corpo="referencia=13", tipo="text/plain", token=TOKEN_OP)
    caso("Tipo de comando desconhecido", "POST", "/controladores/1/comandos", 400,
         corpo={"tipo": "abrir_valvula", "parametros": {}}, token=TOKEN_OP)
    caso("Fator de tempo inválido (7x)", "POST", "/controladores/1/comandos", 400,
         corpo={"tipo": "definir_fator_tempo", "parametros": {"fator": 7}}, token=TOKEN_OP)
    caso("Distúrbio fora da faixa (+12 °C)", "POST", "/controladores/1/comandos", 400,
         corpo={"tipo": "aplicar_disturbio", "parametros": {"disturbio_c": 12}}, token=TOKEN_OP)
    # Comandos válidos que repetem a configuração atual (não alteram a simulação)
    caso("Fator de tempo atual reenviado", "POST", "/controladores/1/comandos", 201,
         corpo={"tipo": "definir_fator_tempo", "parametros": {"fator": INICIAL["fator_tempo"]}}, token=TOKEN_OP)
    caso("Distúrbio atual reenviado", "POST", "/controladores/1/comandos", 201,
         corpo={"tipo": "aplicar_disturbio", "parametros": {"disturbio_c": INICIAL["disturbio_c"]}},
         token=TOKEN_OP)

    if isinstance(criado, dict) and "id" in criado:
        cmd_id, estado = criado["id"], "pendente"
        for _ in range(20):                                    # simulador busca a cada 2 s
            time.sleep(1)
            estado = chamar("GET", f"/comandos/{cmd_id}")[2].get("estado")
            if estado != "pendente":
                break
        caso("Status do comando após o simulador", "GET", f"/comandos/{cmd_id}", 200)
        resultados[-1]["ok"] = estado == "aplicado"
        print(f"      estado final do comando {cmd_id}: {estado}")
        caso("Evento repetido em comando já tratado", "POST", f"/comandos/{cmd_id}/eventos", 409,
             corpo={"estado": "aplicado"}, token=TOKEN_SIM)

    xml = ("<comando><tipo>definir_referencia_termica</tipo>"
           "<parametros><referencia_c>13</referencia_c></parametros></comando>")
    caso("Envio de comando em XML (13 °C)", "POST", "/controladores/1/comandos", 201,
         corpo=xml, tipo="application/xml", aceitar="application/xml", token=TOKEN_OP)
    caso("Consulta do controlador em XML", "GET", "/controladores/1", 200, aceitar="application/xml")
    caso("XML com entidade externa (deve ser recusado)", "POST", "/controladores/1/comandos", 400,
         corpo='<?xml version="1.0"?><!DOCTYPE c [<!ENTITY x SYSTEM "file:///etc/passwd">]><comando>&x;</comando>',
         tipo="application/xml", token=TOKEN_OP)

    caso("Lista filtrada: comandos aplicados", "GET",
         "/controladores/1/comandos?tipo=definir_referencia_termica&estado=aplicado", 200)
    lista = resultados[-1]["resposta"]
    if isinstance(lista, dict):
        resultados[-1]["ok"] = all(c["estado"] == "aplicado" for c in lista["itens"])
    caso("Filtro com estado inválido", "GET", "/controladores/1/comandos?estado=xyz", 400)
    inicio = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    caso("Lista filtrada: telemetria dos últimos 10 min", "GET",
         f"/controladores/1/telemetrias?inicio={inicio}&limite=200", 200)
    caso("Telemetria em XML", "GET", "/controladores/1/telemetrias?limite=2", 200, aceitar="application/xml")

    caso("Webservice de terceiro: previsão de Urupema", "GET", "/previsao", 200)
    if isinstance(resultados[-1]["resposta"], dict):
        resultados[-1]["ok"] &= isinstance(resultados[-1]["resposta"].get("temperatura_atual_c"), (int, float))
    caso("Previsão de novo (deve vir do cache)", "GET", "/previsao", 200)
    if isinstance(resultados[-1]["resposta"], dict):
        resultados[-1]["ok"] = resultados[-1]["resposta"].get("do_cache") is True
    caso("Temperatura ambiente (Urupema + distúrbio)", "GET", "/controladores/1/ambiente", 200)
    amb = resultados[-1]["resposta"]
    if isinstance(amb, dict):
        resultados[-1]["ok"] = abs(amb["temperatura_ambiente_c"]
                                   - (amb["temperatura_urupema_c"] + amb["disturbio_c"])) < 0.01
    caso("Ambiente de controlador inexistente", "GET", "/controladores/99/ambiente", 404)

    SAIDA.parent.mkdir(parents=True, exist_ok=True)
    relatorio = {
        "executado_em": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "base": BASE,
        "aprovados": sum(r["ok"] for r in resultados),
        "total": len(resultados),
        "casos": resultados,
    }
    SAIDA.write_text(json.dumps(relatorio, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n{relatorio['aprovados']}/{relatorio['total']} casos ok. Evidências em {SAIDA}")
    sys.exit(0 if relatorio["aprovados"] == relatorio["total"] else 1)


if __name__ == "__main__":
    try:
        main()
    finally:
        restaurar_referencia()
