FROM alpine
RUN printf '%s\n' '<<EOF' "<<ANOTHER"
RUN cat 0<<-"END.mark"
FROM nginx
	END.mark
FROM busybox
