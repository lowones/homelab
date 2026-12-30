FROM alpine:3.21
RUN apk add --no-cache iperf3 && adduser -D -u 10002 iperf
USER iperf
EXPOSE 5201/tcp 5201/udp
ENTRYPOINT ["iperf3"]
