#!/usr/bin/env bash
# Clona, compila e sobe as duas calculadoras RTC da Receita (perfil offline).
# Requisitos: Java 25 (ex.: apt install openjdk-25-jdk-headless) e Maven (ou o ./mvnw dos repositórios).
set -euo pipefail
# Usa o Maven instalado quando houver (o ./mvnw dos repositórios pode vir sem o jar do wrapper).
MVN="$(command -v mvn || echo ./mvnw)"
DIR="${CALC_DIR:-$HOME/receitafederal}"
mkdir -p "$DIR" && cd "$DIR"
for r in calculadora-rtc-regime-regular calculadora-rtc-simples-nacional; do
  [ -d "$r" ] || git clone --depth 1 "https://github.com/Receitafederal/$r"
done

# Banco SQLite gerado pelo Flyway do repositório do regime geral; o Simples usa o mesmo arquivo.
cd "$DIR/calculadora-rtc-regime-regular"
mkdir -p calculadora/db
[ -f calculadora/db/calculadora-pro.db ] || "$MVN" -q flyway:migrate -Dflyway.configFiles=./flyway/flyway-pro.conf --batch-mode --errors
"$MVN" -q -B package -DskipTests
mkdir -p "$DIR/calculadora-rtc-simples-nacional/calculadora/db"
cp calculadora/db/calculadora-pro.db "$DIR/calculadora-rtc-simples-nacional/calculadora/db/"
(cd "$DIR/calculadora-rtc-simples-nacional" && "$MVN" -q -B package -DskipTests)

if [ "${1:-}" = "--run" ]; then
  (cd "$DIR/calculadora-rtc-regime-regular" && nohup java -Dspring.profiles.active=offline -jar target/api-regime-geral.jar > /tmp/calc-rg.log 2>&1 &)
  (cd "$DIR/calculadora-rtc-simples-nacional" && nohup java -Dspring.profiles.active=offline -jar target/api-simples-nacional.jar > /tmp/calc-sn.log 2>&1 &)
  echo "Subindo: regime geral em :8080/api, Simples em :8082/api (logs em /tmp/calc-*.log)"
fi
