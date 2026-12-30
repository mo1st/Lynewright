# Install Lynewright the easy way

| Your computer | What to do |
|---|---|
| Windows 10 or 11 | [Double-click one file](#windows) |
| Mac | [Run one file](#mac), with Docker Desktop or Podman Desktop |
| Linux | [Copy one line](#linux) |

You need no account, no cloud service and no AI key.

## Windows

You need Windows 11, or Windows 10 version 21H2 or newer, with 8 GB of memory (4 GB is the least) and 30 GB of free disk space (15 GB is the least).

1. Download [Install-Lynewright.cmd](https://github.com/mo1st/Lynewright/raw/main/installers/windows/Install-Lynewright.cmd).
   If the browser shows text instead of saving it, press Ctrl+S and keep the name `Install-Lynewright.cmd`.
2. Double-click it. A black window and a window with the steps open.
3. Choose your sign-in email and press **Install**.
4. If Windows needs a restart, start the same file again afterwards. It goes on from where it was.
5. At the end you see the address, your email and your password. The password is shown only once, so write it down.

The first time takes 15 to 40 minutes. You can use the computer meanwhile.

### What Windows may show

The file has no paid signature, so Windows does not know who made it.

- **"Windows protected your PC"**: press **More info**, then **Run anyway**.
- **"The publisher could not be verified"**: press **Run**.
- **"Do you want to allow this app to make changes?"**: this appears only when WSL must be installed or updated. The program is `cmd.exe` from Microsoft. Press **Yes**.
- If **Smart App Control** is on, Windows 11 can block the file completely. Then use the [line for Linux](#linux) in your own WSL window. Do not switch protection off only for this.

Continue only if you downloaded the file from this repository. To check it:

1. Open the Start menu, write `powershell` and press Enter.
2. Write this line and press Enter:

```powershell
Get-FileHash "$HOME\Downloads\Install-Lynewright.cmd"
```

3. Compare the result with the line in [SHA256SUMS](SHA256SUMS). Capital and small letters do not matter. If they differ, download the file again.

The file is plain text. You can read it with Notepad. What such a check can and cannot tell you stands under [What you trust](#what-you-trust).

### What each step does

| Step | What happens |
|---|---|
| Look at this computer | Reads the Windows version, memory, disk space, virtualization and WSL. Changes nothing. |
| Linux for Windows (WSL) | If WSL is missing or too old, asks you, and then lets Microsoft's own program install or update it. This is the only step that needs an administrator, and it can need a restart. |
| A small Linux for Lynewright | Downloads Ubuntu 24.04 from the makers of Ubuntu, checks it with the checksum from Microsoft's list, and makes a new Linux called `Lynewright`. A Linux that you already have is not changed. The new one cannot see your Windows drives or start Windows programs. |
| Programs inside it | Installs Podman, Compose, Git, curl and Python from Ubuntu, and makes a user without administrator rights. |
| Lynewright | Runs [install.sh](../install.sh) as that user. Only your own computer can open the address. |
| The part that runs apps | Connects the [app helper](../apphelper/README.md). It asks your new Lynewright for a one-time code, inside the same Linux, so you copy nothing. It is the only computer of the new Lynewright, so it runs the apps of all your projects. If this step fails, Lynewright still works, and the last page says why. |
| Start menu | Adds **Lynewright**, **Stop Lynewright**, **Update Lynewright** and **Remove Lynewright**. If you wish, Lynewright also starts when you sign in to Windows. |

Everything is in the folder `%LOCALAPPDATA%\Lynewright`. The file `install.log` there says what happened. It never has your password.

Lynewright runs without an open window. For this, one quiet `wsl.exe` keeps its Linux awake. **Stop Lynewright** ends it and frees the memory.

### Remove it

Choose **Remove Lynewright** in the Start menu. It asks first. Then it deletes the Linux called `Lynewright` with all your lines, runs, files and apps, the Start menu entries and its own files. **This cannot be undone.** WSL and every other Linux stay.

To remove WSL too, open **Settings > Apps** and remove **Windows Subsystem for Linux**. Do this only if nothing else uses it. Docker Desktop, for example, does.

### Options

Most people need none. Open a terminal in the folder of the file and write, for example, `.\Install-Lynewright.cmd -PlanOnly`.

| Option | Meaning |
|---|---|
| `-PlanOnly` | Shows every step and changes nothing |
| `-Console` | Asks in the black window instead of its own window |
| `-Distribution NAME` | Another name for the Linux, if `Lynewright` is taken. Use another `-Folder` too |
| `-Folder PATH` | Another place, for example on a larger disk. Only you, administrators and Windows itself may then open this folder, because the Start menu runs a file in it. So choose a new, empty folder: one with other files in it, or with something of another user, is refused. On a disk that knows no rights, such as most USB sticks, it asks first. The Start menu entries know it; give it again when you start the downloaded file |
| `-Email ADDRESS` | The sign-in email |
| `-Port 8080`, `-AppPort 8090` | The first ports to try. The next free one is used |
| `-Ref main` | A branch, tag or commit of Lynewright. See [Which version you get](#which-version-you-get) |
| `-NoApps` | Leaves out the part that runs apps |

## Mac

You need [Docker Desktop](https://www.docker.com/products/docker-desktop/) or [Podman Desktop](https://podman-desktop.io/downloads). If both are missing, the file explains it and opens the download page.

**The part that builds and runs your own apps needs Linux. It does not run on a Mac.** Everything else works. For apps, connect a Linux computer later, in Lynewright under **Apps > Computers**.

1. Download [Install-Lynewright.command](https://github.com/mo1st/Lynewright/raw/main/installers/macos/Install-Lynewright.command) to the Downloads folder.
2. macOS does not let a downloaded file of this kind start with a double-click. Open the app **Terminal**, write this line and press Return:

```sh
bash ~/Downloads/Install-Lynewright.command
```

3. Answer the questions. At the end the browser opens. The password stands in the Terminal window, only once.

After a restart of the Mac, start it again in the same way to start Lynewright.

To check the file first, compare the result of `shasum -a 256 ~/Downloads/Install-Lynewright.command` with [SHA256SUMS](SHA256SUMS). To see every step without a change, add `--plan` to the line.

To remove Lynewright, run `sh ~/lynewright/uninstall.sh`. It asks before it deletes something. Docker or Podman stays.

## Linux

Install Git, curl, and Docker or Podman with Compose. Then run this line as an ordinary user:

```sh
curl -fsSL https://raw.githubusercontent.com/mo1st/Lynewright/main/install.sh | sh
```

On Ubuntu 24.04 with Podman, use the package `docker-compose-v2` and run `systemctl --user enable --now podman.socket` once. The package `podman-compose` is too old there.

To run apps, open **Apps > Computers** in Lynewright and run the line that it shows. More: [Get started](../docs/getting-started.md).

## Which version you get

| The file you downloaded | The first time | **Update Lynewright**, or starting the file again |
|---|---|---|
| From a release, such as `v0.2.0` | Exactly that release | The newest release |
| From the branch `main`, as the links on this page | The newest state of `main` | The newest state of `main` |

To change what Lynewright follows on Windows, start the file once with `-Ref main`, or with a release such as `-Ref v0.2.0`. On a Mac, write `LYNEWRIGHT_REF=main` in front of the line; it counts for this one time.

At an update on Windows, the file in the Start menu is renewed too. Windows downloads it itself, never through the Linux, and compares it with the `SHA256SUMS` of the same version. If something does not fit, the old file stays, and a line says so.

## What you trust

- **This repository on GitHub, over https.** The files here download `install.sh` and Lynewright from it and run them. Whoever can write to the repository can change what you get. This also counts for a release, because a tag can be moved. If you want to be sure of the exact state, read it first and give its full commit ID with `-Ref`. The later updates follow `main` again.
- **The checksums are no signature.** They come from the same place as the files. They find a damaged or mixed-up download, not a repository that somebody took over. The files have no signature.
- **Others**: Ubuntu and its package sources, Microsoft for WSL, Docker or Podman on a Mac, and the images of the containers that Lynewright names.

## For people who change these files

```sh
bash installers/tests/test_unix.sh
```

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File installers\tests\test_windows.ps1
```

The tests replace WSL, Docker and the Start menu, and install nothing. After a change, write the new checksums. This does it for the branch `main`:

```sh
sh installers/set-version.sh ''
```

For a release, write its version into both files in the commit that gets the tag, and take it out again in the next commit on `main`:

```sh
sh installers/set-version.sh v0.2.0
```

People who should get a release need the link with its tag, for example `https://github.com/mo1st/Lynewright/raw/v0.2.0/installers/windows/Install-Lynewright.cmd`.

**Why one `.cmd` file for Windows?** A double-click on a `.ps1` file opens an editor, and two files get separated when they are downloaded one by one. So the first lines of the `.cmd` file start Windows PowerShell, which reads the rest of the same file as plain text. It also works where Windows does not allow `.ps1` files to run.
