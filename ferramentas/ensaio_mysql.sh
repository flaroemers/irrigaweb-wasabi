#!/usr/bin/env bash
# Laboratório de integração: API em loopback/15000, volume aleatório, sem contêineres da operação.
set -euo pipefail
umask 077
modo=${1:?use baseline (imagens em execução) ou build (código do projeto)}
[[ "$modo" == baseline || "$modo" == build ]] || exit 2
p=$(cd "$(dirname "$0")/.." && pwd)
q=$(mktemp -d "${TMPDIR:-/tmp}/irrigaweb-qa.XXXXXX")
project="irrigaqa-${q##*.}"
project=${project,,}
export API_PORTA=15000 API_BIND=127.0.0.1 FATOR_TEMPO=1
export IRRIGAWEB_QA_DESCARTAVEL=1
for chave in DB_PASSWORD DB_ROOT_PASSWORD TOKEN_OPERADOR TOKEN_SIMULADOR; do
    printf -v "$chave" '%s' "$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
    export "$chave"
done
mkdir -p "$q/db" "$q/ferramentas" "$q/evidencias"
install -m 644 "$p/db/init.sql" "$q/db/init.sql"
cp "$p/docker-compose.yml" "$q/"
cp "$p/ferramentas/"{teste_lotes_mysql,verificar_api,verificar_lotes_online}.py "$q/ferramentas/"
if [[ "$modo" == baseline ]]; then
    image_api=irrigaweb-api:latest
    image_sim=irrigaweb-simulador:latest
else
    image_api="$project-api:qa"
    image_sim="$project-simulador:qa"
fi
printf 'services:\n  db:\n    ports: !reset []\n  api:\n    build: "%s/api"\n    image: %s\n  simulador:\n    build: "%s/simulador"\n    image: %s\n' "$p" "$image_api" "$p" "$image_sim" > "$q/qa.yml"
dc() { docker compose -p "$project" --project-directory "$q" -f "$q/docker-compose.yml" -f "$q/qa.yml" "$@"; }
limpar() {
    dc down -v >/dev/null 2>&1 || true
    if [[ "$modo" == build ]]; then docker image rm "$image_api" "$image_sim" >/dev/null 2>&1 || true; fi
}
trap limpar EXIT
printf 'Ensaio isolado (%s) em 127.0.0.1:%s\n' "$modo" "$API_PORTA"
if [[ "$modo" == build ]]; then dc build api simulador; fi
if ! dc up -d --no-build --wait --wait-timeout 100 db api; then dc logs --tail=25 db api; exit 1; fi
# Os três cenários usam sessões distintas e o teste de frescor roda antes de inserir amostras atuais.
resultado=0
for caso in test_pulso_novo_nao_e_substituido_por_historico_e_idade_e_da_coleta test_reenvio_identico_e_divergente test_sobreposicao_faz_rollback_sem_misturar_lote_e_quadro_unitario; do
    if ! python3 "$q/ferramentas/teste_lotes_mysql.py" "TesteLotesMySQL.$caso"; then resultado=1; fi
done
[[ "$resultado" == 0 ]] || exit "$resultado"
# Recrie somente o volume efêmero para executar o fluxo natural sem os dados dos casos anteriores.
dc down -v
if ! dc up -d --no-build --wait --wait-timeout 100; then dc logs --tail=25 db api simulador; exit 1; fi
python3 "$q/ferramentas/verificar_api.py" http://127.0.0.1:15000
python3 "$q/ferramentas/verificar_lotes_online.py" http://127.0.0.1:15000 --aguardar 130
