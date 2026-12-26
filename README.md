# Yggdrasil Clearnet Exit Node
Lightweight Docker Compose stack that runs an outbound internet (clearnet) exit for [YggMesh](https://github.com/ed-asriyan/YggMesh) nodes.

## 🚀 Quick Start
### 1. Run the exit
You don't need to clone this repository. Run the setup directly using the raw Compose file:
```bash
YGG_PEERS="tcp://1.2.3.4:12345 tls://5.6.7.8:9012" \
docker compose -f <(curl -fsSL https://raw.githubusercontent.com/ed-asriyan/yggmesh-exit-node/access-links/docker-compose.yml) up -d
```

| Variable | Required | Description |
| -------- | -------- | ----------- |
| `YGG_PEERS` | Yes | A space-separated list of Yggdrasil peers. *Find active public peers at [Yggdrasil Public Peers](https://publicpeers.neilalexander.dev).* |
| `YGG_LISTEN` | No | A space-separated list of listen URIs (e.g. `tls://0.0.0.0:443`) to accept peers directly. Publish the ports in the Compose file if you use it. |
| `YGG_PRIV_KEY` | No | The private key of the exit, 128 hex digits. Without it a key is generated at the first start and kept in the `data` volume. |
| `EXIT_USERS` | No | A space-separated list of public keys of nodes that may use the exit without an access link. |

### 2. Create a user
```bash
docker exec yggmesh-exit-node-exit-1 yggmesh-ctl user add alice --devices 5
```
It prints the **access link** of the user, `<public key of the exit>:<UUID>`.

### 3. Give the link to the user
The user adds it to **Exits** in the **Clearnet (the Internet)** section of every node they have. That is all: the nodes register themselves, up to the number of devices you allowed. Nothing has to be restarted, and nobody sends you any keys.

## Users and devices
All commands run in the container, `docker exec yggmesh-exit-node-exit-1 yggmesh-ctl ...`, and take effect within a second. The connections of the other users are not interrupted.

| Command | What it does |
| ------- | ------------ |
| `user add NAME [--devices N]` | Creates a user (5 devices by default) and prints the access link. |
| `user list` | Users and how many devices they have. |
| `user link NAME` | Prints the access link again. |
| `user limit NAME N` | Changes the number of devices. Devices above a lowered limit stay until you remove them. |
| `user rotate NAME [--kick]` | Replaces the access link, if it leaked for example. The devices that are in keep working with the old one; with `--kick` they are removed too and need the new link. |
| `user disable NAME`, `user enable NAME` | Cuts a user off and lets them in again, keeping the devices. |
| `user rm NAME` | Deletes a user with all devices. |
| `device list [USER]` | Devices: host name, public key, address, when they were last seen. |
| `device rm KEY` | Frees the place of a device. `KEY` is its public key or the first digits of it. A device that is still running with a valid link comes back by itself: rotate the link to keep it out. |

A device is a private key: a node that is reset to factory settings gets a new key and takes one more place. If a user has no place left, a new device replaces the one that has not been seen for the longest time, if that is over 7 days; otherwise it is refused until you remove one.

### Backup
The access links contain the public key of the exit, so **they all stop working if its private key is lost**. The key and the users are in the `data` volume:
```bash
docker cp yggmesh-exit-node-exit-1:/data ./yggmesh-exit-backup
```
With this backup the exit can move to another server: the Yggdrasil address belongs to the key, not to the server, so the links stay the same.

## Upgrading from EXIT_USERS
Keep `YGG_PRIV_KEY` and `EXIT_USERS` as they are: the nodes listed there work as before. Move them to access links one by one if you like.

## How it works
[`controller.py`](controller.py) keeps the users and answers the registrations of the nodes on port 17001 (TCP for routers, UDP for phones) of the exit's Yggdrasil address, which a node derives from the public key in the link. Yggdrasil encrypts the requests and guarantees that they come from the key they are about. The controller then gives the new node to the running Yggdrasil-ng (`setTunnelRouting`, from [this fork](https://github.com/ed-asriyan/Yggdrasil-ng/tree/runtime-ckr)) and answers with the exits to use. The nodes repeat the registration every 5 minutes.

## Publishing the image (forks)
The [workflow](.github/workflows/image.yml) publishes `ghcr.io/<owner>/yggmesh-exit-node` with the repository's `GITHUB_TOKEN`: the tag `latest` from `master`, which also deletes the images it replaces, and `access-links` from the branch of that name. After the first run:
1. Open the package (your profile → **Packages** → `yggmesh-exit-node`) → **Package settings** and set **Change visibility** to **Public**, so servers can pull it without logging in.
2. If the cleanup step fails with a permission error, give this repository the **Admin** role under **Manage Actions access** in the same settings.

In a fork, also replace the image name in [docker-compose.yml](docker-compose.yml).
