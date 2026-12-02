# conda-otel-anaconda

The Anaconda provider for [conda-otel](https://github.com/lrandersson/conda-otel). It sends install events to Anaconda.

> **Status:** proof of concept. Do not use in production.

## Telemetry settings

The Anaconda provider is on by default.
To turn it off,  add this to `.condarc`:

```yaml
plugins:
  conda_otel_anaconda: false
```
It can also be disabled from the command-line:
```
conda config --set plugins.conda_otel_anaconda false
```

## License

BSD 3-Clause. See [LICENSE](LICENSE).
