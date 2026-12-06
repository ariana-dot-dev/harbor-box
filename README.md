# harbor-boat

Run [Harbor](https://docs.harborframework.com) trials in [boat](https://boat.dev) sandboxes.

```bash
pip install git+https://github.com/ariana-dot-dev/harbor-box
export BOAT_API_KEY=boat_...
harbor run -d terminal-bench@2.0 -a oracle -n 4 -e harbor_boat:BoatEnvironment
```

Requires Python 3.12 and Harbor 0.28 or later.

## How it works

Each trial gets one boat sandbox. A boat sandbox is a root Ubuntu VM with Docker and Compose.

```
harbor (your machine)
  └── boat sandbox (one per trial, deleted at the end)
        └── docker compose project "harbor"
              ├── main      ← built from the task Dockerfile, or pulled from docker_image
              └── sidecars  ← from the task docker-compose.yaml
```

| Harbor | What happens on boat |
|---|---|
| `start` | Creates a sandbox. Builds the task `Dockerfile`, or pulls `docker_image`. Starts the Compose project. Then sets the network policy. |
| `exec` | Runs the command in the `main` container, as the image user (root by default). Honors `user`, `cwd`, `env` and the timeout. |
| `upload_*`, `download_*` | Copies files to and from the `main` container, as root. |
| Network policy | `no-network` and `allowlist` use the boat network policy. The boat host enforces it for every container. Harbor can change it between phases. |
| Compose tasks | Sidecars run in the same sandbox. Per-service operations work. |
| `stop` | Deletes the sandbox. With `--no-delete`, stops it and keeps its disk. |

The adapter reuses Harbor's own Compose files and its Docker-in-Docker operations. A task behaves as it does on Harbor's local Docker environment.

## API key

```bash
boat api-key create harbor --preset ci
```

A `ci` key runs tasks with a public network. To run tasks with `no-network` or `allowlist`, the key needs the `network.write` action:

```bash
boat api-key create harbor --actions sandbox.create,sandbox.read,sandbox.update,sandbox.stop,sandbox.delete-own,exec,file.read,file.write,network.write,snapshot.read,snapshot.write,account.read
```

Each sandbox is a no-env sandbox: the trial gets none of the secrets of your boat account.

## Options

Pass options with `--ek key=value`.

| Option | Default | Meaning |
|---|---|---|
| `snapshot_cache` | `false` | Save the built images in a boat saved snapshot. See below. |
| `docker_config` | none | Path of a Docker `config.json` with the `auths` of your private registries. |
| `sandbox_type` | `default` | boat machine size: `small`, `default`, `large`, `xlarge`. |
| `ttl_seconds` | `14400` | boat stops the sandbox this long after its start, also when Harbor dies. Set it above your longest trial. |
| `base_url` | `https://boat.dev/api/v1` | boat API base URL. |

## Fast repeat trials

Without the cache, each trial builds or pulls its image. With `--ek snapshot_cache=true`:

1. The first trial of an environment builds the images and saves the sandbox as a boat saved snapshot.
2. Every later trial of the same environment starts from that saved snapshot and does not build.

The name of the saved snapshot is `harbor-<hash>`. The hash covers the task `environment/` directory and `docker_image`. A changed Dockerfile makes a new saved snapshot.

Measured with `e2e/tasks/dockerfile-libreoffice` (the build installs LibreOffice):

| Trial | Environment setup | Whole trial |
|---|---|---|
| No cache | 50 s | 61 s |
| Cache, first trial (build 43 s + save 94 s) | 152 s | 166 s |
| Cache, later trial | 14 s | 31 s |
| Cache, 4 later trials at the same time | 12 to 20 s | 29 to 36 s |

Your plan includes a number of saved snapshots. Above it, each one costs money each day. Delete the ones that you do not use.

## Network policy

| Harbor `network_mode` | boat policy |
|---|---|
| `public` | `open` |
| `no-network` | `deny` |
| `allowlist` | `allow` with `allowed_hosts`. An empty list is `deny`. |

- The adapter sets the policy after the build. The build has the network.
- A policy in `[agent]` or `[verifier]` applies to that phase only.
- Entries can be host names, `*.` wildcards, IPv4 addresses and IPv4 ranges.

## Private registries

```bash
harbor run -p my-task -a oracle -e harbor_boat:BoatEnvironment --ek docker_config=$HOME/.docker/config.json
```

The file must hold the credentials inline, under `auths`. A file that points to a credential store (`credsStore`) does not work in the sandbox. The adapter puts the file under `/tmp` in the sandbox. A saved snapshot does not keep it.

## Limits

- Linux tasks only. No GPUs.
- boat machines have 4 vCPU and 8 GB by default. For a larger task, set `sandbox_type`.
- Not tested: `harbor run --stream` and `--record`, `--force-build` with the cache, commands that print more than 1 MiB.

## Migrate from harbor-box 0.1

| harbor-box 0.1 | harbor-boat |
|---|---|
| `pip install harbor-box` | `pip install git+https://github.com/ariana-dot-dev/harbor-box` |
| `BOX_API_KEY` | `BOAT_API_KEY` |
| `-e harbor_box_environment:BoxEnvironment` | `-e harbor_boat:BoatEnvironment` |

The old import path and the old key name still work.

## End-to-end tests

`e2e/tasks/` holds the tasks that prove each feature on real sandboxes. Each one gives reward 1 with the oracle agent. The script fails if one does not:

```bash
bash e2e/run.sh
```
