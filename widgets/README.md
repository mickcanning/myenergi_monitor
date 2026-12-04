# Desktop widget setup (macOS)

`myenergi.widget` is an [Übersicht](https://tracesof.net/uebersicht/) widget that shows the Overview on your desktop. It reads the app's `/api/overview` endpoint and refreshes every 15 seconds.

Run steps 2, 4 and 5 on your Mac; step 3 is on the machine running the app.

## 1. Install Übersicht

Download it from <https://tracesof.net/uebersicht/>, move it to Applications and open it. It runs from the menu bar.

## 2. Generate a key

Skip this if your app has no `APP_PASSWORD`.

In Terminal:

```sh
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

It prints a random string like `Jx3k…`. Copy it; you'll use it in the next two steps.

## 3. Give the key to the app

Add this line to the app's `.env` (on Unraid/Docker, add it as an environment variable on the container instead):

```
WIDGET_TOKEN=<the key>
```

Then deploy the new image and restart the container, so it has both the new code and the key.

To check, open `http://<your-server>:5001/api/overview` in a browser where you're signed in. You should see JSON.

## 4. Tell the widget where the app is

Back on your Mac, replace the address and key with your own:

```sh
mkdir -p ~/.config/myenergi-widget
printf 'URL=http://192.168.1.50:5001\nTOKEN=<the key>\n' > ~/.config/myenergi-widget/config
chmod 600 ~/.config/myenergi-widget/config
```

- Use the same address you use to open the app. If it's behind nginx with HTTPS, use that `https://…` address.
- If the app has no password, leave it as `TOKEN=` with nothing after it.

The key lives in this file rather than in the widget, so it never ends up in git.

## 5. Add the widget to Übersicht

From your copy of the repo:

```sh
cd ~/repos/myenergi_monitor
git pull
ln -s "$PWD/widgets/myenergi.widget" "$HOME/Library/Application Support/Übersicht/widgets/"
```

Using a link means a later `git pull` updates the widget too. The widget should appear in the top-right corner within a few seconds. If it doesn't, click the Übersicht menu bar icon and choose **Refresh All Widgets**.

## If it shows a warning

| Message | Fix |
|---|---|
| Add URL and TOKEN to ~/.config/myenergi-widget/config | The config file is missing or misnamed. Redo step 4. |
| Can't reach the monitor | The URL is wrong, or the Mac can't reach the server (e.g. you're away from home without a VPN). |
| The widget key wasn't accepted | `TOKEN` on the Mac doesn't match `WIDGET_TOKEN` in the app, or the app hasn't been restarted since you added it. |
| No new readings for … | The widget is working, but the myenergi hub has stopped reporting. |

## Moving it

Edit `top: 24px; right: 24px;` near the end of `myenergi.widget/index.jsx`. You can use `left` or `bottom` instead. Übersicht reloads it when you save.
