# A file of the folder copied with the mode it has in the working tree (e2e/expect/image-build-mode.toml gives
# key.txt mode 0600 there; git keeps 0644).
FROM busy\
box
COPY key.txt /opt/e2e/key.txt
COPY -- --extra /opt/e2e/extra
RUN printf '%s\n' '<<literal' > /opt/e2e/literal
