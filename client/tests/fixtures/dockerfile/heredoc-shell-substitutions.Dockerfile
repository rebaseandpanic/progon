FROM alpine
RUN printf '%s\n' "${value:=default}" # <<NOT_A_DOCUMENT
RUN printf '%s\n' "${value:-${other:=default}}" # <<ALSO_NOT_A_DOCUMENT
RUN printf '%s\n' '${value:=literal}' "\${other:=literal}" "${value:-default}" && cat <<REAL
FROM nginx
REAL
FROM busybox
