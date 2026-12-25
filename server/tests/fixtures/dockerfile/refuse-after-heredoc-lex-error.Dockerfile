FROM alpine
RUN printf '%s\n' "${value:=default}" # <<NOT_A_DOCUMENT
RUN --network=host echo forbidden
