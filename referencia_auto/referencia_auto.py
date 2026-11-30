"""Referência automática da água: operador automático que conversa só com a API.

A cada PERIODO_S:
1. lê a previsão de Urupema em GET /previsao (Open-Meteo, com cache da API). Usa a
   mínima e a máxima das próximas 24 h e, se a previsão falhar, a climatologia do mês;
2. calcula o set point com a lógica do MATLAB (perfil_urupema.calcular), adiantado
   ANTECIPACAO_MIN minutos;
3. arredonda para inteiro, porque a API só aceita referências inteiras, com histerese
   para não oscilar perto de x,5;
4. quando o valor alvo muda, envia POST /controladores/{id}/comandos com
   definir_referencia_termica e acompanha o comando até aplicado, rejeitado ou expirado.

Mudança manual pela interface: o serviço só reenvia quando o alvo calculado muda
(e uma vez na partida). A referência manual vale até o próximo degrau do perfil.
"""
import os
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

import perfil_urupema as perfil

API = os.environ.get("API_URL", "http://localhost:5000/api/v1").rstrip("/")
TOKEN = os.environ.get("TOKEN_OPERADOR", "")
CID = int(os.environ.get("CONTROLADOR_ID", "1"))
PERIODO_S = int(os.environ.get("PERIODO_S", "60"))
ANTECIPACAO_MIN = float(os.environ.get("ANTECIPACAO_MIN", "60"))
HISTERESE_C = float(os.environ.get("HISTERESE_C", "0.1"))
PERIODO_PREVISAO_S = int(os.environ.get("PERIODO_PREVISAO_S", "600"))
FATOR_INICIAL = os.environ.get("FATOR_INICIAL", "")       # ex.: "1" garante tempo real na partida
FUSO = ZoneInfo(os.environ.get("FUSO", "America/Sao_Paulo"))
TIPO = "definir_referencia_termica"

http = requests.Session()
if TOKEN:
    http.headers["Authorization"] = f"Bearer {TOKEN}"


def log(msg):
    print(f"[{datetime.now(FUSO):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def esperar_api():
    while True:
        try:
            r = http.get(f"{API}/controladores/{CID}", timeout=5)
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            log(f"API indisponível ({e.__class__.__name__}); nova tentativa em 5 s")
            time.sleep(5)


def ler_previsao():
    """(t_min, t_max) das próximas 24 h, ou (None, None) se a previsão falhar."""
    try:
        r = http.get(f"{API}/previsao", timeout=10)
        r.raise_for_status()
        d = r.json()
        return float(d["t_min_24h_c"]), float(d["t_max_24h_c"])
    except (requests.RequestException, KeyError, TypeError, ValueError) as e:
        log(f"previsão indisponível ({e.__class__.__name__}); usando a climatologia do mês")
        return None, None


def enviar(tipo, parametros, descricao):
    """Envia um comando e acompanha o estado. Devolve o estado final (ou None se falhou)."""
    try:
        r = http.post(f"{API}/controladores/{CID}/comandos",
                      json={"tipo": tipo, "parametros": parametros}, timeout=5)
    except requests.RequestException as e:
        log(f"falha ao enviar {descricao} ({e.__class__.__name__})")
        return None
    if r.status_code != 201:
        log(f"{descricao}: API respondeu {r.status_code} {r.text.strip()[:200]}")
        return None
    cmd = r.json()
    log(f"{descricao}: comando {cmd['id']} criado ({cmd['estado']})")
    for _ in range(40):                                   # validade do comando: 30 s
        time.sleep(1)
        try:
            estado = http.get(f"{API}/comandos/{cmd['id']}", timeout=5).json()["estado"]
        except (requests.RequestException, KeyError, ValueError):
            continue
        if estado != "pendente":
            log(f"{descricao}: comando {cmd['id']} {estado}")
            return estado
    return "pendente"


def arredondar(sp, atual):
    """Inteiro mais próximo, com histerese em torno do valor atual."""
    if atual is not None and abs(sp - atual) < 0.5 + HISTERESE_C:
        return int(atual)
    return int(round(sp))


def main():
    ctrl = esperar_api()
    ref_min, ref_max = ctrl.get("referencia_min_c", 10), ctrl.get("referencia_max_c", 25)
    log(f"referência automática ligada: controlador {CID}, antecipação {ANTECIPACAO_MIN:g} min, "
        f"faixa do perfil {perfil.SP_MIN_C:g}-{perfil.SP_MAX_C:g} C, faixa da API {ref_min}-{ref_max} C")
    if perfil.SP_MIN_C < ref_min or perfil.SP_MAX_C > ref_max:
        log(f"AVISO: a API aceita só {ref_min}-{ref_max} C; ajuste REF_MIN_C/REF_MAX_C. "
            "Os valores fora da faixa serão limitados.")

    if FATOR_INICIAL and str(ctrl.get("fator_tempo")) != FATOR_INICIAL:
        enviar("definir_fator_tempo", {"fator": int(FATOR_INICIAL)}, f"fator de tempo {FATOR_INICIAL}x")

    t_min = t_max = None
    prox_previsao = 0.0
    ultimo_alvo = None                                     # último alvo enviado por este serviço
    while True:
        if time.monotonic() >= prox_previsao:
            t_min, t_max = ler_previsao()
            prox_previsao = time.monotonic() + PERIODO_PREVISAO_S

        agora_local = datetime.now(timezone.utc).astimezone(FUSO)
        calc = perfil.calcular(agora_local, ANTECIPACAO_MIN / 60, t_min, t_max)
        sp = calc["referencia_continua_c"]
        alvo = min(ref_max, max(ref_min, arredondar(sp, ultimo_alvo)))

        try:
            aplicada = http.get(f"{API}/controladores/{CID}", timeout=5).json().get("referencia_aplicada_c")
        except (requests.RequestException, ValueError):
            aplicada = None

        if alvo != ultimo_alvo:
            if aplicada is not None and float(aplicada) == alvo:
                log(f"alvo {alvo} C já aplicado ({calc['fonte_min_max']}: mín {calc['t_min_c']} C, "
                    f"máx {calc['t_max_c']} C; esperado às {calc['hora_antecipada']:.2f} h = "
                    f"{calc['t_ambiente_esperada_c']} C)")
                ultimo_alvo = alvo
            else:
                estado = enviar(TIPO, {"referencia_c": alvo},
                                f"referência {alvo} C (contínua {sp:.2f} C; ambiente esperado às "
                                f"{calc['hora_antecipada']:.2f} h = {calc['t_ambiente_esperada_c']} C, "
                                f"{calc['fonte_min_max']} {calc['t_min_c']}-{calc['t_max_c']} C)")
                if estado in ("aplicado", "rejeitado"):     # rejeitado: não insiste a cada minuto
                    ultimo_alvo = alvo
        time.sleep(PERIODO_S)


if __name__ == "__main__":
    main()
