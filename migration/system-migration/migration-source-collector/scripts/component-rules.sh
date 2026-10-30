#!/bin/sh
# Trusted collector library and CLI. Never source host configuration or deployment scripts.
# CLI: sh component-rules.sh match <process|package|service|deployment> <text>
# CLI: sh component-rules.sh product <component-id>
# CLI: sh component-rules.sh redact <text>
# match prints a canonical id or nothing; no match is not absence evidence.
# File-index/deployment paths only; never suppress process or package facts.
# Surround with separators to match exact components in absolute/relative paths,
# including directory paths with a trailing slash.
collection_ignored_path() {
  case "/${1#/}/" in
    */kunpeng-migration/*|*/devkit-component-package/*) return 0 ;;
    *) return 1 ;;
  esac
}
component_match() {
  cr_scope=$1
  cr_text=$2
  if [ "$cr_scope" = deployment ] && collection_ignored_path "$cr_text"; then
    return 0
  fi
  printf '%s\n' "$cr_text" | awk -v scope="$cr_scope" '
    {s=tolower($0)}
    function token(pattern) {return s ~ ("(^|[^a-z0-9_])(" pattern ")([^a-z0-9_]|$)")}
    END {
      # Package patterns are anchored: development/client/library packages are not servers.
      if(scope=="package") {
        sub(/:[a-z0-9_-]+$/, "",s)
        if(s ~ /^nginx($|-core$|-full$|-light$)/) print "nginx"
        else if(s ~ /^redis(-server)?$/) print "redis"
        else if(s ~ /^rabbitmq-server$/) print "rabbitmq"
        else if(s ~ /^elasticsearch$/) print "elasticsearch"
        else if(s ~ /^tomcat[0-9]*$/) print "tomcat"
        else if(s ~ /^(wildfly|jboss-as)$/) print "jboss-wildfly"
        else if(s ~ /^(mysql-server|mysql-community-server)$/) print "mysql"
        else if(s ~ /^mariadb-server$/) print "mariadb"
        else if(s ~ /^(docker-ce|docker.io|moby-engine)$/) print "docker"
        else if(s ~ /^podman$/) print "podman"
        else if(s ~ /^(nacos|nacos-server)$/) print "nacos"
        else if(s ~ /^(rocketmq|rocketmq-server)$/) print "rocketmq"
        else if(s ~ /^(tongweb|resin|weblogic)$/) print s
        else if(s ~ /^(dm8|dameng)$/) print "dm"
        else if(s ~ /^(java-[0-9.]+-openjdk|openjdk-[0-9]+-(jdk|jre)(-headless)?)$/) print "java-runtime"
        exit
      }
      if(token("nacos") || s ~ /com\.alibaba\.nacos\./) print "nacos"
      else if(token("rocketmq|mqbroker|mqnamesrv") || s ~ /org\.apache\.rocketmq\./) print "rocketmq"
      else if(token("nginx")) print "nginx"
      else if(token("redis-server|redis_sentinel|redis-sentinel") || (scope=="service" && token("redis"))) print "redis"
      else if(token("rabbitmq|rabbitmq-server") || s ~ /rabbitmq_server/) print "rabbitmq"
      else if(token("elasticsearch")) print "elasticsearch"
      else if(token("tongweb")) print "tongweb"
      else if(token("tomcat[0-9]*|catalina") || s ~ /org\.apache\.catalina\./) print "tomcat"
      else if(token("wildfly|jboss") || s ~ /org\.jboss\./) print "jboss-wildfly"
      else if(token("weblogic") || s ~ /weblogic\.server/) print "weblogic"
      else if(token("resin")) print "resin"
      else if(token("mariadbd|mariadb")) print "mariadb"
      else if(token("mysqld") || (scope=="service" && token("mysql"))) print "mysql"
      else if(token("tnslsnr") || s ~ /ora_pmon_/) print "oracle"
      else if(token("dmserver|dameng")) print "dm"
      else if(token("dockerd") || (scope=="service" && token("docker"))) print "docker"
      else if(token("podman")) print "podman"
      else if(token("java|java[.]bin")) print "java-runtime"
    }'
}
component_product() {
  case "$1" in
    nginx) printf Nginx ;; redis) printf Redis ;; rabbitmq) printf RabbitMQ ;;
    elasticsearch) printf Elasticsearch ;; tomcat) printf 'Apache Tomcat' ;;
    jboss-wildfly) printf 'JBoss/WildFly' ;; java-runtime) printf 'JDK / JRE' ;;
    mysql) printf MySQL ;; mariadb) printf MariaDB ;; oracle) printf 'Oracle Database' ;;
    dm) printf DM ;; tongweb) printf TongWeb ;; resin) printf Resin ;;
    weblogic) printf WebLogic ;; nacos) printf Nacos ;; rocketmq) printf RocketMQ ;;
    docker) printf Docker ;; podman) printf Podman ;;
    application-candidate) printf 'Unclassified deployment candidate' ;;
    *) printf Unknown ;;
  esac
}
component_business_clue() {
  printf '%s\n' "$1" | grep -Eq '\.(jar|war|ear)([[:space:];]|$)|/(webapps|deployments|autodeploy)/|-D(catalina|jboss|nacos|rocketmq|resin)\.'
}
# Preserve harmless path/property/classpath clues, never return arbitrary positional secrets.
component_redact() {
  printf '%s' "$1" | awk 'BEGIN {RS="\034"} {
    gsub(/[\t\r\n]/," ")
    n=split($0,a,/ +/); result=""; hide=0
    for(i=1;i<=n;i++) {
      word=a[i]; lower=tolower(word)
      if(hide) {word="[REDACTED]"; hide=0}
      else if(lower ~ /password|passwd|pwd|secret|token|credential|authorization|api[_-]?key|access[_-]?key|private[_-]?key/) {
        if(word !~ /=|:/) hide=1
        sub(/=.*/,"=[REDACTED]",word)
        if(word==a[i]) word="[REDACTED]"
      } else if(word ~ /[[:alnum:]+.-]+:\/\/[^ \/]+@/) word="[REDACTED]"
      else if(word !~ /^(java|-jar|-cp|-classpath|--class-path|\{|\}|;)$/ &&
              word !~ /^(path=|argv\[\]=)?\/[A-Za-z0-9_.\/*:-]+$/ &&
              word !~ /^-D(catalina\.(home|base)|jboss.home.dir|nacos.home|rocketmq.home.dir)=\/[A-Za-z0-9_.\/*:-]+$/ &&
              word !~ /^(com\.alibaba\.nacos\.|org\.apache\.(rocketmq|catalina)\.)/) word="[REDACTED: unreviewed argument]"
      result=result (i>1 ? " " : "") word
    }
    printf "%s",result
  }'
}
# Native ELF format only: no shebang script, no arbitrary custom executable (path whitelist removed).
component_probe_path() {
  [ -f "$2" ] && [ -x "$2" ] || return 1
  [ "$(od -An -tx1 -N4 "$2" 2>/dev/null | tr -d ' \n')" = 7f454c46 ]
}
# Hard upper bound. If timeout/kill-after is unavailable, skip rather than run unbounded.
component_bounded() {
  command -v timeout >/dev/null 2>&1 || return 125
  timeout -k 1 5 "$@"
}
case "${0##*/}" in
  component-rules.sh)
    case "${1:-}" in
      match) [ $# -eq 3 ] || exit 2; component_match "$2" "$3" ;;
      product) [ $# -eq 2 ] || exit 2; component_product "$2" ;;
      redact) [ $# -eq 2 ] || exit 2; component_redact "$2" ;;
      *) exit 2 ;;
    esac ;;
esac
