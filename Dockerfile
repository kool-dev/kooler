# Build with `make image` to stage the release binary's exact Linux libraries.
FROM scratch
LABEL org.opencontainers.image.source="https://github.com/kool-dev/kooler"
COPY --chown=65532:65532 .docker/rootfs/ /
COPY kooler /kooler
COPY console/ /console/
USER 65532:65532
ENV KOOLER_DATA=/data KOOLER_BIND=0.0.0.0 KOOLER_UI=/console
ENV KOOLER_PEER_CA=/etc/ssl/certs/ca-certificates.crt
EXPOSE 9000
HEALTHCHECK --interval=15s --timeout=5s --start-period=5s CMD ["/kooler","health"]
ENTRYPOINT ["/kooler"]
CMD ["serve"]
