# 可选离线片名翻译 / Optional offline title translation

**默认关闭。** 不需要翻译时，不执行下面的命令，保持 `JAVMASTER_TRANSLATE_URL` 未设置。自托管模型不需要付费 API 或密钥。第一次安装需要联网；之后翻译服务只加入专用 Docker 内网，没有主机端口，不要添加反向代理。模型不随 JavMaster 分发。

**Disabled by default.** Leave `JAVMASTER_TRANSLATE_URL` unset and skip these steps unless wanted. No paid API, account or key. The operator downloads the image and models once; inference runs on an isolated Docker network without a published port. Do not expose it through a reverse proxy. Models are not bundled with JavMaster.

### 1. 安装并测试 / Install and test

在 Docker 主机上，把 `compose.translation.yml` 放到独立目录，在该目录运行；不要覆盖应用的 Compose 文件。下列命令只管理翻译项目。先停服务再重新准备模型。无需每次启动重新下载。

Place `compose.translation.yml` in its own directory on the Docker host, not over the application Compose file. Run the following commands there. Stop the translator before re-running preparation; preparation is not needed on normal starts.

```sh
T=compose.translation.yml
# First install only: online, four SHA-256-checked upstream files in a dedicated named volume.
docker compose -p javmaster-translation -f "$T" --profile model-setup run --rm -T prepare-models
# The runtime sees only the read-only model volume and an internal Docker network.
docker compose -p javmaster-translation -f "$T" --profile translation up -d --wait jm-translator
# Verify translation, not just /languages. This does not need a host port.
docker compose -p javmaster-translation -f "$T" exec -T jm-translator /app/venv/bin/python - <<'PY'
import json, urllib.request
for target in ('en', 'zh'):
    data = dict(q='雨の駅で君を待つ', source='ja', target=target, format='text')
    req = urllib.request.Request('http://127.0.0.1:5000/translate', json.dumps(data).encode(), {'Content-Type':'application/json'})
    with urllib.request.urlopen(req, timeout=30) as response:
        print(target, json.load(response)['translatedText'])
PY
```

### 2. 仅在决定启用时接入 / Connect the application only if opting in

下面是**应用端** Compose 覆盖片段，不属于翻译 Compose。保留 `download-bot` 现有环境、网络和其他服务，只为后端增加第二张专用网络和完整 URL。合并并检查配置后，在自己的维护窗口重新创建应用容器以应用环境变更。本验证未连接或重启生产应用。

This is an **application-side** Compose overlay, not part of the translator file. Preserve the backend's existing environment, networks and other services. Add only this private network and the full URL to the calling backend. Review the merged configuration, then recreate the app container only in your approved maintenance window. The proof did neither. Only attach trusted callers: peers can reach the API without authentication.

```yaml
services:
  download-bot:
    environment:
      JAVMASTER_TRANSLATE_URL: http://jm-translator:5000/translate
    networks:
      default: {}       # keep existing JavMaster connectivity
      translation: {}
networks:
  translation:
    external: true
    name: javmaster-translation_private
```

**停用 / Disable:** 在应用端撤销上述 URL 和专用网络，在获准的维护窗口应用配置，然后执行 `docker compose -p javmaster-translation -f compose.translation.yml --profile translation down`。保留模型卷可离线再次启用；仅在明确要删除模型时才加 `-v`。本配置不自动重启容器；Docker 主机重启后如需翻译，重新执行 `up`。

Remove the URL and private network from the application at an approved maintenance window, then run the `down` command above. The model volume is retained for offline reuse unless `-v` is explicitly supplied. The translator does not auto-restart on host reboot; repeat the `up` step when wanted.

### 容量、质量 / Footprint and quality

| TrueNAS 隔离实测 / Isolated NAS proof | 结果 / Result |
|---|---|
| Linux/amd64 image (LibreTranslate 1.10.0) | 659,747,631 bytes Docker image size; digest in Compose |
| Argos `ja → en` 1.1 / `en → zh` 1.9 downloads | 117,155,716 / 70,743,021 bytes |
| MiniSBD `ja.onnx` / `en.onnx` downloads | 698,618 / 188,043 bytes |
| All model downloads / installed home volume, apparent size | 180.0 / 211.2 MiB |
| Resource caps / observed cgroup peak after ten requests | 2 CPU, 2 GiB RAM, no extra swap / 547.5 MiB; OOM kills: 0 |
| Install (image already present) / first healthy start | 4.860 s / 5.805 s on this NAS and connection |
| Five synthetic titles, sequential first run | English: 0.114–0.791 s; Chinese: 0.484–0.897 s per request |

中文经过英语中转，不是日中直译。`雨の駅で君を待つ` 得到 `Waiting for you in a rainy station` / `在雨站等着你`；`春の列車はまだ来ない` 却是 `Recent Trains Still Not Come` / `最近的列车仍然没有来`，把“春天”错译成“最近”。不要当作正式片名、人物名或文件名；请保留日文原题。只测试了五个虚构片名，未评估真实片库、长简介或并发负载。

Chinese pivots through English. The first example preserves the gist but reads awkwardly. The second changes *spring* into *recent* in both languages. Use results as reading aids, not canonical titles, names or filenames. Keep the Japanese original. Five invented titles are not a quality benchmark; neither a real library, long descriptions nor concurrent load was tested.

**模型出处 / Provenance:** Argos `argosopentech/argospm-index`, revision `ff90de60728f7c1338ff6b75974e4c89b2442d22`, and `LibreTranslate/MiniSBD` release `v0.0.1`. Exact upstream URLs, SHA-256 pins and sizes are in the Compose file. Model/download availability is required for fresh installations. A digest mismatch stops preparation; do not bypass it. Download bytes are not included in this setup.
