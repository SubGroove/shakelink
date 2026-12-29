# shakelink

A small SeedLink v4 server that runs on a Raspberry Shake. It receives the Shake's datacast (UDP) packets, converts each one to a miniSEED 3 record with Steim2 compression, and keeps recent records in a size-limited database. Clients that disconnect can resume where they left off.

It is a single Python file with no dependencies beyond Python 3.5 or later.

Clients must support **SeedLink v4 and miniSEED 3**. Older clients that only speak SeedLink v3 will not work.

This server provides robust access to the low-latency data feed of a Shake using modern, open and standardized protocols and formats.  Not all existing SeedLink software will be able to receive data from this service, and the data stream is not intended for archiving due to the inefficiency of the low latency data packetization.

## Install on the Shake

You need the Shake's station code (such as `R1234`) and its SSH password.

### 1. Get the code and install it

Log in to the Shake. If `rs.local` is not found, use the Shake's IP address.

```sh
ssh myshake@rs.local
```

The remaining commands run on the Shake. Download the code with `git`, which is already installed there:

```sh
cd ~
git clone https://github.com/SubGroove/shakelink.git
cd shakelink
```

If the Shake has no internet access, clone the repository on your computer instead, copy it over with `scp -r shakelink myshake@rs.local:`, then run `cd ~/shakelink` on the Shake.

Then install the files:

```sh
python3 --version       # must be 3.5 or later
sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin shakelink
sudo mkdir -p /opt/shakelink
sudo install -d -o shakelink -g shakelink /opt/shakelink/data
sudo cp shakelink.py /opt/shakelink/
sudo cp shakelink.service /etc/systemd/system/
```

The service runs as the new `shakelink` user, which can only write to the `data` directory.

### 2. Edit the service

```sh
sudo nano /etc/systemd/system/shakelink.service
```

In the `ExecStart` line, replace `RXXXX` with your station code. For station `R1234` it becomes:

```
ExecStart=/usr/bin/python3 /opt/shakelink/shakelink.py --network AM --station R1234 --location 00 --udp 0.0.0.0:8889 --db /opt/shakelink/data/shakelink.db --max-mb 500
```

Keep `--udp 0.0.0.0:8889`.

Check free space with `df -h /opt` and lower `--max-mb` if necessary. As a rough estimate, 500 MB holds a week or more of one 100 Hz channel.

### 3. Start it

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now shakelink
```

It now starts automatically at boot.

### 4. Send datacast to it

1. On the Shake, find the address of its internal Docker network:

   ```sh
   ip -4 addr show docker0
   ```

   It is the address after `inet`, without the `/16`, such as `172.17.0.2`. It can differ between Shakes, so use the one shown on yours.
2. Open `http://rs.local/` in a browser and go to **Settings > DATACAST**.
3. Add a stream with that address as the target host and `8889` as the target port, then save.

The Shake does not need a restart. This address is internal to the Shake, so it keeps working if your router gives the Shake a different IP address, or if there is no network. Do not use `127.0.0.1`: the Shake's data software runs in a Docker container, where that address means the container itself.

If no data arrives (see step 5), use the Shake's address on your local network instead, such as `192.168.1.50`, which `hostname -I` lists. In that case reserve the address in your router, because the datacast target must be changed whenever the address changes. Keep only one of the two entries, or every packet is sent twice.

### 5. Check that it works

```sh
sudo journalctl -u shakelink -f
```

Within a few seconds of datacast arriving you should see the channel and its measured rate:

```
INFO clock is synchronized
INFO EHZ: sample rate is 100 Hz
```

Then, from another computer, connect with a SeedLink v4 client on port 18010. For example, with [seedlink-client](https://pypi.org/project/seedlink-client/) (Python 3.11 or later):

```sh
pip install seedlink-client
seedlink-client -Q rs.local:18010                           # list streams
seedlink-client -p -S AM_R1234:00_E_H_Z rs.local:18010      # print new records
```

## Identifiers

| | Option | Default | Example |
|---|---|---|---|
| Network | `--network` | `AM` | `AM` |
| Station | `--station` | required | `R1234` |
| Location | `--location` | `00` | `00`, or `""` for none |
| Channel | from the datacast | | `EHZ` |

The example gives the source ID `FDSN:AM_R1234_00_E_H_Z`. In SeedLink that is station `AM_R1234`, stream `00_E_H_Z`.

Stored records keep the codes they were created with. If you change any of these, also give a new `--db` file.

## Other options

| Option | Default | Purpose |
|---|---|---|
| `--udp` | `0.0.0.0:8889` | Address and port that receive datacast |
| `--listen` | `0.0.0.0:18010` | SeedLink address and port |
| `--db` | `shakelink.db` | Database file |
| `--max-mb` | `500` | Database size limit (minimum 16); the oldest records are removed first |
| `--max-clients` | `10` | Simultaneous clients |
| `--org` | `Raspberry Shake datacast` | Description reported to clients |
| `--commit` | `0.25` | Seconds between database commits; new records reach clients after a commit |
| `--ntp-holdover` | `4` | Hours to trust the clock after its last NTP update |
| `--ntp-log` | `300` | Seconds between log messages while data is being dropped |
| `--no-ntp-check` | off | Keep data even when the clock is not synchronized |
| `--version` | | Print the version and exit |

With the supplied service, `--db` must be in a directory that the `shakelink` user can write to. After editing the service file, apply the change with:

```sh
sudo systemctl daemon-reload
sudo systemctl restart shakelink
```

## Troubleshooting

**No `sample rate` line in the log.** No usable datacast is arriving. Check that the target host in the Shake's DATACAST settings is the `docker0` address from step 4, or the Shake's current IP address if you used that instead, and that the target port matches `--udp`.

**`dropping datacast: ...`** The clock is not synchronized to a network time source, so the record times could be wrong. shakelink starts accepting data once it is. If the Shake has no network time, `--no-ntp-check` keeps the data anyway, but its times may be wrong.

**`the sample rate is not a steady 50 or 100 Hz`.** Only these two rates are supported. This can also mean that many packets are being lost.

**The first records arrive late.** After a start, records are held for about 1 second at 100 Hz, or 3 seconds at 50 Hz, while the sample rate is measured.

## Security

There is no password or encryption. Anyone who can reach port 18010 can read the data, and with `--udp 0.0.0.0:8889` anyone who can reach that port could send false data. Use it on a trusted network and do not forward these ports from the internet. The supplied service runs as an unprivileged user, not as root.

## Update or remove

To update, run on the Shake:

```sh
cd ~/shakelink
git pull
sudo cp shakelink.py /opt/shakelink/
sudo systemctl restart shakelink
```

This keeps your edited service file and the stored data. Re-flashing the SD card removes shakelink and its data.

To remove it, delete the DATACAST entry, then:

```sh
sudo systemctl disable --now shakelink
sudo rm /etc/systemd/system/shakelink.service
sudo systemctl daemon-reload
sudo rm -r /opt/shakelink       # also deletes the stored data
sudo userdel shakelink
rm -rf ~/shakelink              # the cloned source code
```

## Tests

The tests need only Python. From the source directory:

```sh
python3 -m unittest -v
```

## Changes

See [CHANGELOG.md](CHANGELOG.md).

## License

Copyright 2026 Chad Trabant ([ORCID 0000-0002-6184-3568](https://orcid.org/0000-0002-6184-3568))

Apache License 2.0, see [LICENSE](LICENSE).
