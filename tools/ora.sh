#!/usr/bin/env bash
# 只读查询 MES Oracle：bash tools/ora.sh "SELECT ..."
JDK="F:/00 MES相关/AI使用/Mestar_Home-7415-final/jdk1.8.0_181"
OJDBC="F:/00 MES相关/AI使用/Mestar_Home-7415-final/config/lib/ojdbc6-11.2.0.3.jar"
OUT="$(cd "$(dirname "$0")" && pwd -W)/classes"
"$JDK/bin/java.exe" -cp "$OJDBC;$OUT" OraQuery "$1"
