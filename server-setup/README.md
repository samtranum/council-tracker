# Council Document Search: HTTPS, password and Claude connector

These files set up the Hetzner server (178.105.145.32) so that:

- **https://councildocumentsearch.ie** shows the search page, behind a username and password
- **https://councildocumentsearch.ie/mcp/…** is a private connector that Claude can use
- port 5000 can no longer be reached from the internet
- everything starts again by itself after a reboot

| File | What it is |
|---|---|
| `install.sh` | Does all of the setup on the server. It's safe to run again. |
| `mcp_server.py` | The connector Claude talks to. It only reads the documents and never changes them. |
| `requirements.txt` | The software the connector needs. |

## Step 1: Hetzner Cloud Firewall (in your web browser)

1. Go to https://console.hetzner.cloud, open your project, and click **Firewalls** in the left menu.
2. **If no firewalls are listed:** nothing to do, go to step 2.
3. **If a firewall is listed:** click it, then under **Inbound rules** add:
   - Protocol **TCP**, Port **80**, Source **Any IPv4** and **Any IPv6**
   - Protocol **TCP**, Port **443**, Source **Any IPv4** and **Any IPv6**
   - If there's a rule for port **5000**, delete it (click the bin icon).
   - Keep the rule for port **22**. That's how you log in.
   - Click **Save changes**.

## Step 2: Run the setup on the server

Open **PowerShell** on your computer and log in to the server. Use the same key file you use for the crawler, and change the path to match yours:

```
ssh -i C:\Users\yourname\.ssh\council_key root@178.105.145.32
```

Once you're logged in, paste this line and press Enter:

```
curl -fsSL https://raw.githubusercontent.com/samtranum/council-tracker/claude/gallant-thompson-90dna9/server-setup/install.sh -o install.sh && bash install.sh
```

It takes about 2 to 5 minutes. At the end it prints a box with:

- the search page **password** (the username is `council`)
- your private **connector URL** (it starts with `https://councildocumentsearch.ie/mcp/`)

These details are also saved on the server. To show them again later, log in and run:

```
cat /root/council-search-ACCESS-DETAILS.txt
```

## Step 3: Add the connector in Claude

1. In Claude (claude.ai or the desktop app), go to **Customize → Connectors**.
2. Click **+ Add**, then **Add custom connector**.
3. Paste the **connector URL** from step 2 (the whole thing, including the long code at the end), then click **Continue**.
4. Name it something like *Council Documents*. For **Sign-in method**, choose **No sign-in**, then click **Add**. (The long code in the URL is the password.)
5. In a chat, click **+** (bottom left), then **Connectors**, and switch on *Council Documents*.

Try asking: *"Search the council documents for O'Devaney Gardens since 2023 and summarise what was decided."*

**Other way to set it up:** enter the address `https://councildocumentsearch.ie/mcp`, choose sign-in method **API key** sent as **Authorization: Bearer**, and paste the key from the same box.

## Keeping the documents up to date

The server now fetches new Dublin City documents itself, every night at about 3:20am (`council_crawler.py`). It also fills in the council and committee names on older documents. You no longer need to run `crawler.py` on your PC for Dublin City. In fact please don't, because uploading from the PC would overwrite the server's up-to-date index.

- **Watch a crawl as it runs:** `journalctl -u council-crawl -f` (press Ctrl+C to stop watching)
- **Start one now:** `systemctl start --no-block council-crawl`
- **See when it last ran and will next run:** `systemctl list-timers council-crawl`

Fingal is switched off, because its website hasn't been crawlable. To switch it on, edit `/etc/systemd/system/council-crawl.service`: add the line `Environment=CRAWL_FINGAL=1` under `[Service]`, then run `systemctl daemon-reload`.

## Keep it private

Anyone who has the connector URL can search the documents. Don't share it. If it leaks, run these on the server to make a new one:

```
rm /opt/dcc-search/mcp_token
```

```
bash install.sh
```

Then remove the connector in Claude and add it again with the new URL.

## If something goes wrong

- **No HTTPS at the end of the setup:** check step 1, wait a minute, then run `bash install.sh` again.
- **See what a part is doing:** `systemctl status council-search`, `systemctl status council-mcp`, `systemctl status caddy`
- **Check port 5000 is closed:** open `http://178.105.145.32:5000` in your browser. It should *not* load.
