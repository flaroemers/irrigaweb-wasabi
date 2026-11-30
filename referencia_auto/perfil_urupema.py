"""Perfil diário de temperatura de Urupema e referência automática da água.

Porte de ../../Matlab_logica/temperatura_urupema.m (mesma lógica em Controlador_urupema.m):

- Climatologia mensal de Urupema (EPAGRI/CIRAM): máximas médias e mínimas médias.
- Curva diária em sino (bell_temp_diaria): base na mínima, pico na máxima às 14 h
  e temperatura média, (máx + mín) / 2, às 9 h e às 19 h.
- diferenca(h) = curva(h) - T_ref_mes, com T_ref_mes = (máx + mín) / 2 do mês.
- Faixa desejada para o set point: 7 a 11 °C.
- "Distúrbio adiantado": a curva é avaliada adiantada para o controle reagir antes.

O .m deixou em aberto como a curva vira set point. A regra usada aqui (ver
referencia_continua) é linear: a menor mínima média do ano (2,9 °C, junho) vai para
7 °C e a maior máxima média (24,6 °C, janeiro) vai para 11 °C. Assim o set point
segue o clima do mês e o ciclo do dia, dentro de 7 a 11 °C. Nos dias e horários quentes
ele fica mais alto e nos frios mais baixo, o que reduz o esforço do Peltier.
A previsão do dia (mínima e máxima da Open-Meteo) substitui a climatologia do mês
quando está disponível.
"""
import math
from datetime import datetime

# Climatologia mensal de Urupema (°C), EPAGRI/CIRAM; mesma ordem e valores do .m (jan..dez)
TEMP_MAX_MEDIA = [24.6, 24.4, 22.3, 20.3, 16.8, 15.6, 15.7, 17.2, 18.6, 19.5, 21.5, 23.8]
TEMP_MEDIA = [18.2, 18.0, 16.0, 13.7, 10.8, 8.8, 9.0, 10.2, 12.0, 13.5, 15.0, 17.3]
TEMP_MIN_MEDIA = [12.9, 12.9, 10.8, 8.0, 5.5, 2.9, 3.0, 3.8, 6.4, 8.1, 9.4, 11.8]

# Horários do .m: a curva vale T_ref às 9 h e às 19 h, com pico no meio (14 h)
H1, H2 = 9.0, 19.0

# Faixa desejada para o set point (comentário do .m: "desejado é entre 7 a 11 C")
SP_MIN_C, SP_MAX_C = 7.0, 11.0
# Extremos da climatologia anual, mapeados para SP_MIN_C e SP_MAX_C
T_CLIMA_MIN = min(TEMP_MIN_MEDIA)     # 2,9 °C
T_CLIMA_MAX = max(TEMP_MAX_MEDIA)     # 24,6 °C


def bell_temp_diaria(hora, h1, h2, t_ponto, t_min, t_max):
    """Igual à função local do .m (aceita hora fracionária)."""
    mu = (h1 + h2) / 2
    half_width = abs(h2 - h1) / 2
    amplitude = t_max - t_min
    if amplitude <= 0:
        return t_min
    y_edge = t_ponto - t_min
    sigma = half_width / math.sqrt(2 * math.log(amplitude / y_edge))
    return t_min + amplitude * math.exp(-((hora - mu) ** 2) / (2 * sigma ** 2))


def clima_mes(mes):
    """(mínima média, máxima média, T_ref = ponto médio) do mês 1..12."""
    t_min, t_max = TEMP_MIN_MEDIA[mes - 1], TEMP_MAX_MEDIA[mes - 1]
    return t_min, t_max, (t_max + t_min) / 2


def curva_dia(hora, t_min, t_max):
    """Temperatura esperada na hora do dia (0..24, fracionária) para um dia com essa mín./máx."""
    return bell_temp_diaria(hora % 24, H1, H2, (t_max + t_min) / 2, t_min, t_max)


def curva_mes(mes, hora):
    t_min, t_max, _ = clima_mes(mes)
    return curva_dia(hora, t_min, t_max)


def diferenca_mes(mes, hora):
    """diferenca(m, h) do .m: curva diária do mês menos T_ref do mês."""
    return curva_mes(mes, hora) - clima_mes(mes)[2]


def referencia_continua(t_ambiente_c):
    """Temperatura ambiente esperada -> set point (°C), linear e limitado a 7..11 °C."""
    frac = (t_ambiente_c - T_CLIMA_MIN) / (T_CLIMA_MAX - T_CLIMA_MIN)
    return min(SP_MAX_C, max(SP_MIN_C, SP_MIN_C + frac * (SP_MAX_C - SP_MIN_C)))


def calcular(instante_local: datetime, antecipacao_h=1.0, t_min_dia=None, t_max_dia=None):
    """Set point para o instante local de Urupema.

    t_min_dia/t_max_dia: previsão do dia (Open-Meteo). Sem previsão, usa a climatologia do mês.
    Devolve um dicionário com o set point contínuo e os valores intermediários (para log/documento).
    """
    mes = instante_local.month
    clima_min, clima_max, t_ref_mes = clima_mes(mes)
    usa_previsao = t_min_dia is not None and t_max_dia is not None and t_max_dia >= t_min_dia
    t_min, t_max = (t_min_dia, t_max_dia) if usa_previsao else (clima_min, clima_max)

    hora = instante_local.hour + instante_local.minute / 60 + instante_local.second / 3600
    hora_alvo = hora + antecipacao_h                  # distúrbio adiantado
    t_esperada = curva_dia(hora_alvo, t_min, t_max)
    sp = referencia_continua(t_esperada)
    return {
        "mes": mes,
        "hora_local": round(hora, 3),
        "hora_antecipada": round(hora_alvo % 24, 3),
        "fonte_min_max": "previsao" if usa_previsao else "climatologia",
        "t_min_c": round(t_min, 2),
        "t_max_c": round(t_max, 2),
        "t_ref_mes_c": round(t_ref_mes, 2),
        "t_ambiente_esperada_c": round(t_esperada, 2),
        "diferenca_c": round(t_esperada - t_ref_mes, 2),
        "referencia_continua_c": round(sp, 3),
    }


if __name__ == "__main__":
    # Tabela rápida: set point por hora para cada mês (climatologia, antecipação de 1 h)
    print("mês  " + " ".join(f"{h:>4d}" for h in range(0, 24, 2)))
    for m in range(1, 13):
        linha = []
        for h in range(0, 24, 2):
            r = calcular(datetime(2026, m, 15, h), antecipacao_h=1.0)
            linha.append(f"{r['referencia_continua_c']:4.1f}")
        print(f"{m:>3d}  " + " ".join(linha))
