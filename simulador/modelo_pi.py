"""Porte em Python do perfil Controlador_Observador_Ts_10_v6.m (Projeto Integrador).

Planta identificada (tensão no Peltier -> desvio da temperatura da água, °C):
    G(s) = (3.7982e-4 s - 1.8457e-6) / (s^2 + 0.0054 s + 1.0072e-6)
Controle discreto Ts = 10 s: realimentação de estados estimados + integrador
(alocação de polos), observador de estados, feedforward N_bar, saturação ±12 V
e quantização PWM 0-255 — tudo do mesmo arquivo .m, sem misturar com o .ino.

O modelo trabalha em DESVIO em torno de T_base: Tin = T_base + y.
u > 0 resfria (ganho DC ≈ -1,83 °C/V), como PWM_esfria no firmware.
"""
import warnings

import numpy as np
from scipy.signal import BadCoefficients, cont2discrete, place_poles, tf2ss

PERFIL_ID = "Controlador EE PI"
TS = 10.0                       # período de amostragem do perfil (s)
V_MAX = 12.0
QSI_MAX = 86000.0               # limite do integrador usado no .m
RUIDO_SENSOR = 0.0625           # resolução do DS18B20 usada no .m (°C)

NUM = [0.0, 3.7982e-4, -1.8457e-6]
DEN = [1.0, 0.0054, 1.0072e-6]

with warnings.catch_warnings():
    warnings.simplefilter("ignore", BadCoefficients)   # zero inicial do numerador; inofensivo
    A, B, C, D = tf2ss(NUM, DEN)
N_ESTADOS = A.shape[0]

AD, BD, CD, _, _ = cont2discrete((A, B, C, D), TS, method="zoh")

# Sistema aumentado contínuo com integrador d(qsi)/dt = r - y; entradas [u, r]
_AA = np.block([[A, np.zeros((N_ESTADOS, 1))], [-C, np.zeros((1, 1))]])
_BA = np.block([[B, np.zeros((N_ESTADOS, 1))], [np.zeros((1, 1)), np.ones((1, 1))]])
AAD, BAD, _, _, _ = cont2discrete(
    (_AA, _BA, np.zeros((1, N_ESTADOS + 1)), np.zeros((1, 2))), TS, method="zoh"
)

POLO_RAPIDO, POLO_LENTO = -0.0052, -0.0002
_POLOS_CTRL = np.exp(np.array([2.2 * POLO_RAPIDO, 3.20 * POLO_LENTO, 3.25 * POLO_LENTO]) * TS)
KD = place_poles(AAD, BAD[:, [0]], _POLOS_CTRL).gain_matrix.ravel()          # [k1, k2, k3]

_POLOS_OBS = np.exp(np.array([5 * POLO_RAPIDO, 5 * POLO_LENTO]) * TS)
L = place_poles(AD.T, CD.T, _POLOS_OBS).gain_matrix.T.ravel()

_M = np.block([[AD - np.eye(N_ESTADOS), BD], [CD, np.zeros((1, 1))]])
N_BAR = float(np.linalg.solve(_M, np.r_[np.zeros(N_ESTADOS), 1.0])[-1])

# Ganho estático da planta discreta (°C/V), usado para converter o distúrbio de °C para V
GANHO_DC = float((CD @ np.linalg.solve(np.eye(N_ESTADOS) - AD, BD)).item())


class ControladorSimulado:
    """Planta + controlador + observador, um passo de TS segundos por chamada.

    desvio_ambiente_c: T_amb - t_base, em °C. O modelo foi identificado com o ambiente em
    t_base (22 °C); qualquer outra temperatura ambiente é um distúrbio. Sem controle, a água
    tende à temperatura ambiente, então o desvio é também a variação da água em regime.
    Entra na planta como tensão equivalente na entrada (desvio / GANHO_DC); o observador não
    o conhece, e é o integrador do controlador que o rejeita.
    """

    def __init__(self, t_base=22.0, ref_c=15.0, ruido=True, semente=None, tin_inicial=None, desvio_ambiente_c=0.0):
        self.t_base = float(t_base)
        self.ref_c = float(ref_c)
        self.ruido = ruido
        self._rng = np.random.default_rng(semente)
        self.x = np.zeros(N_ESTADOS)      # estados reais da planta (desvio)
        self.xh = np.zeros(N_ESTADOS)     # estados estimados pelo observador
        self.qsi = 0.0                    # integrador do erro
        self.desvio_ambiente_c = float(desvio_ambiente_c)
        if tin_inicial is not None:
            self._partir_em_regime(float(tin_inicial))

    def _partir_em_regime(self, tin):
        """Retomada sem salto: planta, observador e integrador em equilíbrio com Tin = tin.

        Usa a mesma matriz de equilíbrio do N_bar: [(Ad - I) Bd; Cd 0][x; u] = [0; y0].
        O integrador recebe o valor que faz o controlador produzir exatamente esse u.
        """
        y0 = tin - self.t_base
        sol = np.linalg.solve(_M, np.r_[np.zeros(N_ESTADOS), y0])
        x_ss = sol[:N_ESTADOS]
        u_ss = float(sol[-1]) - self._disturbio_v()     # parte da entrada que vem do controle
        if abs(u_ss) > V_MAX:                               # fora do alcance do Peltier: parte do zero
            return
        self.x = x_ss.copy()
        self.xh = x_ss.copy()
        r = self.ref_c - self.t_base
        self.qsi = float((N_BAR * r - u_ss - KD[0] * x_ss[0] - KD[1] * x_ss[1]) / KD[2])

    def _disturbio_v(self):
        return self.desvio_ambiente_c / GANHO_DC

    def passo(self):
        y = (CD @ self.x).item()
        if self.ruido:
            y += self._rng.normal(0.0, RUIDO_SENSOR)
        r = self.ref_c - self.t_base

        u = -(KD[0] * self.xh[0] + KD[1] * self.xh[1] + KD[2] * self.qsi) + N_BAR * r
        u = float(np.clip(u, -V_MAX, V_MAX))
        pwm = int(abs(u) * 255 / V_MAX)                    # quantização como no .m
        u_ap = float(np.sign(u) * pwm * V_MAX / 255)

        qsi = (AAD[2, 2] * self.qsi + AAD[2, 0] * self.xh[0] + AAD[2, 1] * self.xh[1]
               + BAD[2, 0] * u_ap + BAD[2, 1] * r)
        self.qsi = float(np.clip(qsi, -QSI_MAX, QSI_MAX))

        erro_obs = y - (CD @ self.xh).item()
        self.xh = AD @ self.xh + BD.ravel() * u_ap + L * erro_obs
        self.x = AD @ self.x + BD.ravel() * (u_ap + self._disturbio_v())

        sentido = "resfriar" if u_ap > 0 else "aquecer" if u_ap < 0 else "parado"
        return {
            "tin_c": round(self.t_base + y, 2),
            "referencia_c": self.ref_c,
            "u_v": round(u_ap, 2),
            "pwm_0_255": pwm,
            "sentido": sentido,
        }


if __name__ == "__main__":
    # Conferência rápida: compare estes valores com os impressos pelo .m no MATLAB.
    np.set_printoptions(precision=6, suppress=False)
    print("Perfil:", PERFIL_ID, " Ts =", TS, "s")
    print("Kd    =", KD)
    print("L     =", L)
    print("N_bar =", N_BAR)
    print("Ganho DC =", GANHO_DC, "°C/V")
    c = ControladorSimulado(ruido=False)
    for k in range(1, 6 * 360 + 1):                       # 6 h simuladas
        saida = c.passo()
        if k == 3 * 360:
            c.ref_c = 13.0
        if k % 180 == 0:
            print(f"{k * TS / 3600:4.1f} h  {saida}")
