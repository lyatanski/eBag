# Grafonnet toolchain: builds the Grafana dashboards in this directory from Jsonnet.
# The sources are mounted at /src at run time, so editing a dashboard needs no rebuild.
FROM golang:1.27.5-alpine3.25 AS tools
RUN apk add --no-cache git \
 && go install github.com/google/go-jsonnet/cmd/jsonnet@v0.22.0 \
 && go install github.com/jsonnet-bundler/jsonnet-bundler/cmd/jb@v0.6.0
WORKDIR /jsonnet
# The lock file pins grafonnet to a commit.
COPY jsonnetfile.json jsonnetfile.lock.json ./
RUN jb install

FROM alpine:3.25.0
COPY --from=tools /go/bin/jsonnet /go/bin/jb /usr/local/bin/
COPY --from=tools /jsonnet/vendor /jsonnet/vendor
RUN adduser -D -u 10001 grafonnet && mkdir /out && chown grafonnet /out
USER grafonnet
# Writes one JSON file per dashboard to /out, removing the previous build's files first.
ENTRYPOINT ["sh", "-c", "rm -f /out/*.json && exec jsonnet -J /jsonnet/vendor -m /out \"$@\"", "--"]
CMD ["/src/main.jsonnet"]
