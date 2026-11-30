"""Processo do simulador: executa o controle do PI e conversa com a API.

- O tempo simulado segue o relógio real multiplicado pelo fator de tempo (1 = tempo real,
  60 = acelerado). O fator muda por comando da API, sem reiniciar o simulador.
- A cada 2 s busca comandos pendentes (referência, fator de tempo, distúrbio) e responde
  aplicado/rejeitado. Nada muda no controle sem um comando.
- A cada cinco passos envia um lote de quadros de telemetria.
- A cada 60 s lê a temperatura ambiente na API: T_amb = temperatura atual de Urupema
  (Open-Meteo) + ruído uniforme ±1 °C por passo + distúrbio. O modelo recebe T_amb - T_BASE.
- O distúrbio é um pulso: a amplitude pedida vale por DURACAO_PULSO_S de tempo SIMULADO
  (1 h) e depois volta sozinha a 0. A telemetria informa a amplitude e o tempo restante.
Se a API cair, o controle continua com a última configuração válida.
"""
import os
import random
import time
import uuid
from collections import deque
from datetime import datetime, timezone

import requests

from modelo_pi import PERFIL_ID, TS, ControladorSimulado

API = os.environ.get("API_URL", "http://localhost:5000/api/v1").rstrip("/")
TOKEN = os.environ.get("TOKEN_SIMULADOR", "")
FATOR_PADRAO = int(os.environ.get("FATOR_TEMPO", "1"))
CID = int(os.environ.get("CONTROLADOR_ID", "1"))
T_BASE = float(os.environ.get("T_BASE_C", "22.0"))
REF_MIN = int(os.environ.get("REF_MIN_C", "10"))
REF_MAX = int(os.environ.get("REF_MAX_C", "25"))
FATORES = (1, 60)
DIST_MAX_C = 10.0
DURACAO_PULSO_S = 3600          # 1 h simulada
PERIODO_COMANDOS_S = 2
PERIODO_AMBIENTE_S = 60
TAMANHO_LOTE = 5
MAX_LOTES_PENDENTES = 12
RETENTATIVA_LOTE_S = 2

SESSAO = f"sim-{uuid.uuid4().hex}"

http = requests.Session()
if TOKEN:
    http.headers["Authorization"] = f"Bearer {TOKEN}"


def log(msg):
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


def agora_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Relogio:
    """Converte tempo real em passos de controle; o fator pode mudar no meio da execução."""

    def __init__(self, fator):
        self.fator = fator
        self.passos = 0
        self._base_t = time.monotonic()
        self._base_passos = 0

    def mudar_fator(self, fator):
        self._base_t, self._base_passos, self.fator = time.monotonic(), self.passos, fator

    def passos_devidos(self):
        return self._base_passos + int((time.monotonic() - self._base_t) * self.fator / TS) + 1

    def proximo_passo(self):
        return self._base_t + (self.passos - self._base_passos) * TS / self.fator


def estado_inicial():
    """Retoma da API a última configuração aplicada e a última Tin.

    Sem histórico (ou sem API), parte de 15 °C, fator padrão, sem distúrbio e água em T_base.
    """
    for tentativa in range(30):
        try:
            r = http.get(f"{API}/controladores/{CID}", timeout=3)
            r.raise_for_status()
            d = r.json()
            ref = d.get("referencia_aplicada_c")
            fator = d.get("fator_tempo") if d.get("fator_tempo") in FATORES else FATOR_PADRAO
            return {"ref": float(ref) if ref is not None else 15.0, "tin": d.get("tin_c"),
                    "fator": fator, "disturbio": float(d.get("disturbio_c") or 0.0),
                    "restante": int(d.get("disturbio_restante_s") or 0), "pulso_comando_id": d.get("pulso_comando_id")}
        except requests.RequestException as e:
            log(f"API ainda indisponível ({e.__class__.__name__}); tentativa {tentativa + 1}")
            time.sleep(2)
    return {"ref": 15.0, "tin": None, "fator": FATOR_PADRAO, "disturbio": 0.0, "restante": 0,
            "pulso_comando_id": None}


class Ambiente:
    """Soma a base meteorológica, o ruído independente por passo e o pulso opcional."""

    def __init__(self, disturbio_c, restante_s, pulso_comando_id=None):
        # Retomada após reinício: só continua o pulso se ainda faltava tempo
        self.restante_s = max(0, restante_s) if disturbio_c else 0
        self.disturbio_c = disturbio_c if self.restante_s > 0 else 0.0
        self.pulso_comando_id = pulso_comando_id
        self.urupema_c = None
        self.ruido_c = 0.0
        self.meteorologia_em = None
        self.meteorologia_estado = "base"

    def iniciar_pulso(self, amplitude_c, ctrl):
        self.disturbio_c = float(amplitude_c)
        self.restante_s = DURACAO_PULSO_S if amplitude_c else 0
        self.aplicar(ctrl)

    def avancar(self, ctrl, rng=random):
        """Sorteia antes de integrar, inclusive ao recuperar passos atrasados."""
        self.ruido_c = rng.uniform(-1.0, 1.0)
        self.aplicar(ctrl)

    def concluir(self):
        """Conta o passo já registrado; o pulso vale inclusive no último intervalo."""
        if self.restante_s > 0:
            self.restante_s -= int(TS)
            if self.restante_s <= 0:
                log(f"fim do pulso de distúrbio ({self.disturbio_c:+.1f} C)")
                self.restante_s = 0
                self.disturbio_c = 0.0

    @property
    def tamb_c(self):
        return (self.urupema_c if self.urupema_c is not None else T_BASE) + self.ruido_c + self.disturbio_c

    def marcar_indisponivel(self):
        self.meteorologia_estado = "retida" if self.urupema_c is not None else "base"

    def atualizar(self):
        try:
            r = http.get(f"{API}/controladores/{CID}/ambiente", timeout=8)
            r.raise_for_status()
            dados = r.json()
            temperatura = float(dados["temperatura_urupema_c"])
            instante = dados["meteorologia_em"]
            if not -50 <= temperatura <= 60 or not isinstance(instante, str):
                raise ValueError("temperatura ou timestamp inválido")
            self.urupema_c, self.meteorologia_em = temperatura, instante
            self.meteorologia_estado = "atual"
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            self.marcar_indisponivel()
            log(f"clima indisponível ({e.__class__.__name__}); usando {self.meteorologia_estado}")

    def aplicar(self, ctrl):
        ctrl.desvio_ambiente_c = self.tamb_c - T_BASE


def interpretar(cmd, ctrl, relogio, amb):
    """Aplica o comando se for válido; devolve (estado, detalhe)."""
    tipo, p = cmd.get("tipo"), cmd.get("parametros") or {}
    if tipo == "definir_referencia_termica":
        ref = p.get("referencia_c")
        if isinstance(ref, int) and REF_MIN <= ref <= REF_MAX:
            ctrl.ref_c = float(ref)
            return "aplicado", f"referencia {ref} C aplicada no perfil {PERFIL_ID}"
    elif tipo == "definir_fator_tempo":
        fator = p.get("fator")
        if fator in FATORES and isinstance(fator, int):
            relogio.mudar_fator(fator)
            return "aplicado", "tempo real (1x)" if fator == 1 else f"tempo acelerado {fator}x"
    elif tipo == "aplicar_disturbio":
        d = p.get("disturbio_c")
        if isinstance(d, (int, float)) and not isinstance(d, bool) and abs(d) <= DIST_MAX_C:
            amb.iniciar_pulso(d, ctrl)
            amb.pulso_comando_id = cmd["id"]
            return "aplicado", ("pulso cancelado; permanecem a base meteorológica e o ruído" if d == 0 else
                                f"pulso de {d:+.1f} C por {DURACAO_PULSO_S // 60} min simulados: "
                                f"ambiente {amb.tamb_c:.1f} C")
    return "rejeitado", "comando fora do permitido pelo perfil"


def tratar_comandos(ctrl, relogio, amb):
    r = http.get(f"{API}/controladores/{CID}/comandos",
                 params={"estado": "pendente", "limite": 50}, timeout=3)
    r.raise_for_status()
    for cmd in sorted(r.json()["itens"], key=lambda c: c["id"]):
        estado, detalhe = interpretar(cmd, ctrl, relogio, amb)
        resp = http.post(f"{API}/comandos/{cmd['id']}/eventos",
                         json={"estado": estado, "detalhe": detalhe}, timeout=3)
        if resp.status_code == 409:
            log(f"comando {cmd['id']} já não estava pendente (expirou ou foi tratado)")
        else:
            resp.raise_for_status()
            log(f"comando {cmd['id']} ({cmd.get('tipo')}): {estado} - {detalhe}")


class LotesTelemetria:
    def __init__(self):
        self.parcial = []
        self.prontos = deque(maxlen=MAX_LOTES_PENDENTES)
        self._atraso = 0
        self._falha = None

    def adicionar(self, quadro):
        self.parcial.append(quadro)
        if len(self.parcial) == TAMANHO_LOTE:
            if len(self.prontos) == self.prontos.maxlen:
                log(f"fila cheia: descartando lote mais antigo, passos {self.prontos[0][0]['sequencia']}–"
                    f"{self.prontos[0][-1]['sequencia']}")
            self.prontos.append(self.parcial)
            self.parcial = []

    def enviar_pronto(self):
        """Tenta um lote; devolve atraso real até a próxima tentativa (zero para avançar)."""
        if not self.prontos:
            return 0
        lote = self.prontos[0]
        try:
            enviar_lote(lote)
        except requests.RequestException as e:
            status = e.response.status_code if e.response is not None else None
            if status in (400, 409, 413, 415, 422):
                log(f"lote rejeitado HTTP {status}; descartando passos "
                    f"{lote[0]['sequencia']}–{lote[-1]['sequencia']}")
            else:
                motivo = f"HTTP {status}" if status is not None else type(e).__name__
                if motivo != self._falha:
                    extra = "; verificar configuração/token" if status in (401, 403, 404, 405) else ""
                    log(f"envio de telemetria suspenso ({motivo}{extra}); lote preservado na fila")
                self._falha = motivo
                self._atraso = min(60, max(RETENTATIVA_LOTE_S, 2 * self._atraso))
                return self._atraso
        else:
            if self._falha:
                log("envio de telemetria restabelecido")
        self.prontos.popleft()
        self._atraso = 0
        self._falha = None
        return 0


def executar_passo(ctrl, relogio, amb, rng=random):
    amb.avancar(ctrl, rng=rng)
    saida = ctrl.passo()
    relogio.passos += 1
    quadro = {**saida, "sessao_id": SESSAO, "sequencia": relogio.passos, "medido_em": agora_iso(),
              "tempo_simulado_s": relogio.passos * int(TS), "fator_tempo": relogio.fator,
              "disturbio_c": amb.disturbio_c, "disturbio_restante_s": amb.restante_s,
              "temperatura_urupema_c": amb.urupema_c, "temperatura_ambiente_c": round(amb.tamb_c, 3),
              "ruido_ambiente_c": round(amb.ruido_c, 3), "meteorologia_em": amb.meteorologia_em,
              "meteorologia_estado": amb.meteorologia_estado, "pulso_comando_id": amb.pulso_comando_id}
    amb.concluir()
    return quadro


def enviar_lote(quadros):
    http.post(f"{API}/controladores/{CID}/telemetrias/lote", json={"quadros": quadros},
              timeout=3).raise_for_status()


def main():
    ini = estado_inicial()
    amb = Ambiente(ini["disturbio"], ini["restante"], ini["pulso_comando_id"])
    amb.atualizar()
    ctrl = ControladorSimulado(t_base=T_BASE, ref_c=ini["ref"], tin_inicial=ini["tin"],
                               desvio_ambiente_c=amb.tamb_c - T_BASE)
    relogio = Relogio(ini["fator"])
    partida = f"retomando Tin = {ini['tin']} C" if ini["tin"] is not None else f"água em T_base = {T_BASE} C"
    log(f"sessão {SESSAO}, perfil {PERFIL_ID}, Ts={TS:.0f} s, fator {relogio.fator}x, "
        f"referência {ctrl.ref_c} C, Urupema {amb.urupema_c} C + distúrbio {amb.disturbio_c:+.1f} C "
        f"= ambiente {amb.tamb_c:.1f} C, {partida}")

    lotes = LotesTelemetria()
    comandos_ok = True
    prox_cmd = prox_tel = time.monotonic()
    prox_amb = prox_cmd + PERIODO_AMBIENTE_S
    while True:
        # Os passos seguem o relógio real: se a rede travar o laço (timeouts com a API fora do
        # ar), os passos atrasados são executados em seguida, sem perder tempo de controle.
        devidos = relogio.passos_devidos()
        while relogio.passos < devidos:
            lotes.adicionar(executar_passo(ctrl, relogio, amb))
        agora_m = time.monotonic()
        if agora_m >= prox_amb:
            prox_amb = agora_m + PERIODO_AMBIENTE_S
            amb.atualizar()
        if agora_m >= prox_cmd:
            prox_cmd = agora_m + PERIODO_COMANDOS_S
            try:
                tratar_comandos(ctrl, relogio, amb)
            except requests.RequestException as e:
                if comandos_ok:
                    log(f"consulta de comandos falhou ({type(e).__name__}); controle local continua")
                comandos_ok = False
            else:
                if not comandos_ok:
                    log("consulta de comandos restabelecida")
                comandos_ok = True
        if lotes.prontos and agora_m >= prox_tel:
            atraso = lotes.enviar_pronto()
            prox_tel = time.monotonic() + atraso
        prazos = [relogio.proximo_passo(), prox_cmd, prox_amb]
        if lotes.prontos:
            prazos.append(prox_tel)
        time.sleep(max(0.0, min(prazos) - time.monotonic()))


if __name__ == "__main__":
    main()
