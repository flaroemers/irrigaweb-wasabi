-- IrrigaWeb Wasabi — esquema do banco da aplicação (MySQL 8).
-- Executado automaticamente na primeira subida do contêiner (volume vazio).
-- Todos os horários são gravados em UTC pela aplicação.

SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS controladores (
  id                    INT PRIMARY KEY,
  nome                  VARCHAR(60)  NOT NULL,
  perfil_id             VARCHAR(40)  NOT NULL,
  referencia_aplicada_c DECIMAL(4,1) NULL,
  habilitado            BOOLEAN      NOT NULL DEFAULT TRUE,
  ultima_comunicacao    DATETIME     NULL,
  fator_tempo           SMALLINT     NOT NULL DEFAULT 1,    -- 1 = tempo real, 60 = acelerado
  disturbio_c           DECIMAL(3,1) NOT NULL DEFAULT 0,    -- amplitude do último comando aceito
  pulso_comando_id      BIGINT       NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS telemetrias (
  id               BIGINT AUTO_INCREMENT PRIMARY KEY,
  controlador_id   INT          NOT NULL,
  sessao_id        VARCHAR(40)  NOT NULL,
  sequencia        INT          NOT NULL,
  medido_em        DATETIME     NOT NULL,
  recebido_em      DATETIME     NOT NULL,
  tempo_simulado_s INT          NOT NULL,
  tin_c            DECIMAL(5,2) NOT NULL,
  referencia_c     DECIMAL(4,1) NOT NULL,
  u_v              DECIMAL(5,2) NOT NULL,
  pwm_0_255        SMALLINT     NOT NULL,
  sentido          ENUM('resfriar','aquecer','parado') NOT NULL,
  fator_tempo      SMALLINT     NULL,
  disturbio_c      DECIMAL(3,1) NOT NULL DEFAULT 0,
  temperatura_urupema_c  DECIMAL(4,1) NULL,   -- Open-Meteo, current.temperature_2m
  temperatura_ambiente_c DECIMAL(4,1) NULL,   -- base + ruído + pulso (entrada do modelo)
  disturbio_restante_s   INT NULL,            -- tempo simulado que falta no pulso de 1 h
  ruido_ambiente_c       DECIMAL(4,3) NULL,
  meteorologia_em        DATETIME NULL,
  meteorologia_estado    VARCHAR(8) NULL,     -- atual, retida ou base; NULL em quadros legados
  pulso_comando_id       BIGINT NULL,          -- versão do comando de distúrbio que gerou o quadro
  CONSTRAINT fk_tel_ctrl FOREIGN KEY (controlador_id) REFERENCES controladores(id),
  UNIQUE KEY uq_quadro (controlador_id, sessao_id, sequencia),
  KEY ix_periodo (controlador_id, medido_em)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS lotes_telemetria (
  id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
  controlador_id     INT NOT NULL,
  sessao_id          VARCHAR(40) NOT NULL,
  primeira_sequencia INT NOT NULL,
  recebido_em        DATETIME NOT NULL,
  conteudo_sha256    CHAR(64) NOT NULL,
  FOREIGN KEY (controlador_id) REFERENCES controladores(id),
  UNIQUE KEY uq_lote (controlador_id, sessao_id, primeira_sequencia),
  KEY ix_lote_recente (controlador_id, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS comandos (
  id              BIGINT AUTO_INCREMENT PRIMARY KEY,
  controlador_id  INT         NOT NULL,
  tipo            VARCHAR(40) NOT NULL,
  parametros_json JSON        NOT NULL,
  estado          ENUM('pendente','aplicado','rejeitado','expirado') NOT NULL DEFAULT 'pendente',
  solicitado_em   DATETIME    NOT NULL,
  expira_em       DATETIME    NOT NULL,
  CONSTRAINT fk_cmd_ctrl FOREIGN KEY (controlador_id) REFERENCES controladores(id),
  KEY ix_filtro (controlador_id, tipo, estado),
  KEY ix_expira (estado, expira_em)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS eventos_comando (
  id          BIGINT AUTO_INCREMENT PRIMARY KEY,
  comando_id  BIGINT       NOT NULL,
  estado      ENUM('aplicado','rejeitado','expirado') NOT NULL,
  detalhe     VARCHAR(255) NULL,
  ocorrido_em DATETIME     NOT NULL,
  CONSTRAINT fk_evt_cmd FOREIGN KEY (comando_id) REFERENCES comandos(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS previsoes (
  id            BIGINT AUTO_INCREMENT PRIMARY KEY,
  consultado_em DATETIME     NOT NULL,
  latitude      DECIMAL(6,3) NOT NULL,
  longitude     DECIMAL(6,3) NOT NULL,
  t_min_24h_c   DECIMAL(4,1) NULL,
  t_max_24h_c   DECIMAL(4,1) NULL,
  chuva_24h_mm  DECIMAL(5,1) NULL,
  resposta_json JSON         NOT NULL,
  KEY ix_consulta (consultado_em)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

INSERT INTO controladores (id, nome, perfil_id, referencia_aplicada_c)
VALUES (1, 'Água do circuito frio', 'Controlador EE PI', 15.0);
