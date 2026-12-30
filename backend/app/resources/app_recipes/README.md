# Languages

Each file here teaches Lynewright one language: how to recognise a project, how to download its packages, how to build it and how to start it. A new language is one new file. No code has to be changed.

Put your own files into any folder and name that folder in `LYNEWRIGHT_APP_RECIPES_DIR`. A file with the `id` of a bundled language replaces that language. A file with a mistake is reported and left out; the others keep working.

## A small example

```yaml
format: lynewright-app-recipe/1
id: lua
name: Lua
detect_files: [main.lua]
build_image: docker.io/library/debian:bookworm-slim
run_image: docker.io/nickblah/lua:5.4
variants:
  - id: plain
starts:
  - {when_file: main.lua, argv: [lua, main.lua]}
notes: Programs without packages.
```

## The fields

| Field | Meaning |
|---|---|
| `priority` | The highest is tried first. Below 50 means: only when nothing else fits, and only in the main folder |
| `detect_files` | One of these files is enough. `*` stands for a part of a name |
| `build_image`, `run_image` | Full names with a version. The registry must be admitted: Docker Hub, GitHub, Quay, Microsoft and Amazon public, or what `LYNEWRIGHT_APP_REGISTRIES` lists |
| `versions` | For each version the images that differ. Other keys become placeholders for the steps |
| `version_files` | File and pattern. The first group is the wish, for example `>=3.11,<4` or `^22`. `>= ` before the pattern means: the number is the lowest version that works |
| `default_version` | Used when it fits the wish. Otherwise the newest version that fits, or the lowest one after `>= ` |
| `environment` | Settings of the running program |
| `variants` | Package tools. The first one with one of its `when_files` is used, so put the special ones first. The last one has no `when_files` and always fits |
| | `when_files: ["@alone"]` fits a project that needs no package at all. Put it first, with no `fetch` and no `build_hosts`, so that nothing can be reached |
| `starts` | Ways to start. The first that fits is proposed, the others are offered |
| `limits` | Memory, time and disk, when the usual values are too small |
| `notes` | Plain words for the person who approves |

A step is `argv`, a list of words. No shell reads it, so `&&` or `*` do nothing. Use `[sh, -c, "…"]` only when there is no other way. `optional: true` lets the build go on when the step fails.

### Starts

`when_file` is a file name, several with `|` between them, or a pattern. `**/*.py` means all folders, without tests, examples and packages of others. `when_text` is a regular expression that is searched in that file. `uses:NAME` before it also wants the project to depend on NAME.

Four names are not files, but lists that are read from the usual project files:

- `@depends`: one package name in each line
- `@scripts`: `name=command` from `package.json`
- `@programs`: `name place`, the programs that the project itself declares
- `@main`: the main file of a package

These placeholders can be used in `argv` and `environment` of a start: `{port}`, `{file}`, `{module}` (`src/shop/main.py` becomes `shop.main`), and `{1}` to `{9}` for the groups of `when_text`. In a step `{version}` and the extra keys of `versions` can be used.

`kind` is `service`, `command` or `background`. When the start does not use `{port}`, Lynewright also looks at the source to see whether the program opens a port, and asks when it is not sure.

## Where things are

The helper relies on this, and so can a recipe:

- `/work` is the only folder that is kept between the steps, and it can be written. The source is in `/work/src`. A step starts in `/work/src`, or in the chosen folder of the project below it.
- `HOME` is `/work/home` and `TMPDIR` is `/work/tmp`. Keep downloads in `/work/cache` or `/work/deps`. They are thrown away after the build.
- `fetch` steps reach only `build_hosts`, through a proxy that is named in `HTTPS_PROXY`, `HTTP_PROXY` and their lowercase forms. There is no name lookup, so a tool must use the proxy.
- `build` steps have no network at all.
- After the last step the folder of the project becomes `/app` in the run image, and `/work/out`, when it exists, becomes `/app/.out`. Nothing else is taken over. Links stay links, so they must point to something inside `/app`.
- All steps and the program run as user 10001, without any special right, and the root of the container is read-only.
- The program starts in `/app`. It can write only to `/tmp` and to its data folder. `HOME` is `/tmp`, and `PORT` holds the port.

So put packages for running into the project folder, for example `/work/src/.lw`, and name their later place (`/app/.lw`) in `environment`. Finished programs belong in `/work/out`. `PATH` cannot be set for the running program; write the whole path in `argv`.

## Rules

1. Only downloads belong in `fetch`. Turn off install scripts there (`npm ci --ignore-scripts`). When a package tool has to run something of the project to know what to download, say so in `notes`.
2. Everything that runs code of the project or its packages belongs in `build`, with the offline switch of the tool.
3. List only the hosts that are really needed.
4. Pin the images to a version.

`_system_packages.yaml` is not a language. It lists the Debian packages that well-known libraries need, and the setup adds them to the plan. Your folder can have such a file too.

## Trying a recipe

`backend/app/tests/fixtures/app_projects` has a tiny project for each language, with one real package. `backend/app/tests/test_app_setup.py` checks every recipe without a container. A recipe is proven only when a real project was downloaded, built without network, and answered as user 10001 on a read-only root.
