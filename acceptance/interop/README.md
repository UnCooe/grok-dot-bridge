# MCP to A2A interop check

Run this optional black-box test locally. It uses the [Python Hello World agent](https://github.com/a2aproject/a2a-samples/tree/81e5f1bec7f6e47ff3e48ad4c3d405479337e002/samples/python/agents/helloworld) and the [TypeScript Sample Agent](https://github.com/a2aproject/a2a-js/tree/5e23fb60dbd79121f54b4ede75c0ef56c2fb0a1c/src/samples/agents/sample-agent) as independent A2A 1.0 JSON-RPC receivers. Both return deterministic text. The official Python MCP client uses Streamable HTTP and temporary bearer identities. No model, account login, desktop automation, production database or real contact is involved.

## Prepare a fresh lab

Tested with PowerShell 7, Git, Python 3.11, uv, Node 24 and npm 11. Start in the repository root in a fresh shell. Keep the lab outside the repository. The two public checkouts and package installs require network access. Review them before running. The harness checks the source revisions and requires clean sample trees.

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$lab = (New-Item -ItemType Directory -Path '../review-v05/lab').FullName
$env:TEMP = (New-Item -ItemType Directory -Path "$lab/tmp").FullName
$env:TMP = $env:TEMP
$env:UV_CACHE_DIR = "$lab/uvcache"
$env:npm_config_cache = "$lab/npmcache"
$env:NPM_CONFIG_USERCONFIG = "$lab/empty.npmrc"
$env:NPM_CONFIG_GLOBALCONFIG = "$lab/global.npmrc"
$env:GIT_TERMINAL_PROMPT = '0'

git init "$lab/a2a-samples"
git -C "$lab/a2a-samples" sparse-checkout set samples/python/agents/helloworld
git -C "$lab/a2a-samples" -c credential.helper= fetch --depth=1 https://github.com/a2aproject/a2a-samples.git 81e5f1bec7f6e47ff3e48ad4c3d405479337e002
git -C "$lab/a2a-samples" checkout --detach FETCH_HEAD
git init "$lab/a2a-js"
git -C "$lab/a2a-js" -c credential.helper= fetch --depth=1 https://github.com/a2aproject/a2a-js.git 5e23fb60dbd79121f54b4ede75c0ef56c2fb0a1c
git -C "$lab/a2a-js" checkout --detach FETCH_HEAD

uv --no-config venv --python 3.11 --no-python-downloads "$lab/env"
uv --no-config pip install --python "$lab/env/Scripts/python.exe" --only-binary=:all: -r "$lab/a2a-samples/samples/python/agents/helloworld/requirements.txt" mcp==1.30.0
npm ci --prefix "$lab/a2a-js" --ignore-scripts --no-audit --no-fund
```

## Run and interpret

Keep ports 9999 and 41241 free. The upstream TS sample omits a bind host. Always launch through this harness. Its process-local `loopback.cjs` restricts the listener to 127.0.0.1 without changing the checked-out sources. The Python sample binds to 127.0.0.1 itself. The test starts and stops its own child processes, chooses free loopback ports for the relay, and deletes its temporary databases, test tokens and logs on exit.

```powershell
& "$lab/env/Scripts/python.exe" -E -s -B acceptance/interop/run.py "$lab"
```

Exit code zero prints a JSON summary. Keep assertions enabled. The run fails if the relay source fingerprint changes. Compare the following evidence across revisions.

| Check | Evidence required |
| --- | --- |
| Receiver substitution | Each card advertises A2A 1.0 over JSON-RPC. The same MCP client sends identical digits to both contacts. The returned artifact matches each receiver's own format. |
| Routing and retries | Two chats send identical text. The later Python request finishes first by relay timestamp. Both receiver logs show one execution each despite a repeated submission. |
| Independent initiation | Two MCP identities each open a new task to the other and retrieve distinct replies. This is separate from the two A2A examples, which only respond. |
| Access | Missing authentication, an unlisted contact, an automatic request to a mailbox, conflicting retry input, unrelated reads and replies, wrong or missing session, and a revoked grant are rejected. |
| Interrupted delivery | A separate test relay stops after the TS executor starts but before its delayed answer. Recovery by request ID returns `unknown`. Submitting the same ID again causes no second execution in the observed period. |
| Durable result | The client disconnects before completion. After stopping both receivers and restarting the relay with the same task file, the original client retrieves the saved answer. |

The tests cover these implementations and timings only. They do not measure model quality, prove autonomous desktop handling or guarantee delivery after an unconfirmed send.
