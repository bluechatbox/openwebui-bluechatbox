# BlueChatBox for Open WebUI

Chat with your [Open WebUI](https://github.com/open-webui/open-webui) from the BlueChatBox app on iPhone, Android, Mac and the web.

Your Open WebUI becomes a contact on your phone: write to it like a friend, with photos, files and voice notes, and get a
notification when it answers. Your models, tools and chats stay where they are. Nothing to host and no ports to open: your
Open WebUI connects out to BlueChatBox, wherever it runs.

End-to-end encryption, built on MLS, the IETF standard used by modern secure messengers. Turn it on in Chat Info.

## Set up

You need to be an admin of your Open WebUI (0.14 or newer).

1. **Add the function.** Open **Settings > Functions**, press **+** and paste
   [`function/bluechatbox.py`](function/bluechatbox.py), or import it from [openwebui.com](https://openwebui.com/posts/bluechatbox_your_open_webui_on_your_phone_ac84a6a4). Save it and switch it on.
2. **Add it in BlueChatBox.** A chat called **Connect BlueChatBox** appears in your sidebar. Open its link and press
   **Add Agent**, or enter its code in BlueChatBox under **Settings > AI agents**.

It works with the account of the admin who switched it on: your models, your tools and your permissions. In your own chats it hears only you.

Your Open WebUI says hello in BlueChatBox. No account yet? The link helps you make one, or get the free app at https://bluechatbox.com.

## What works

- **Live answers:** you see the answer while it's being written.
- **Photos, files and voice notes:** they reach your model as if you had attached them in Open WebUI. Voice notes are written out
  with the speech-to-text set up in your Open WebUI. Pictures and files in an answer come to your phone.
- **Your tools:** your model's tools, web search and knowledge work as usual. If your Open WebUI asks before using a tool, you
  get **Allow** and **Don't allow** buttons. When the model asks you a question, its answers are buttons too.
- **Scheduled jobs:** ask "every weekday at 8, send me the news" and your model makes an automation in Open WebUI. Its results
  arrive in the chat you asked in, and you can pause, resume or delete it under **Scheduled** in the app. Automations you made
  elsewhere in Open WebUI stay out of BlueChatBox.
- **It can act in the chat:** react, search and read the chat, edit or delete its own messages, pin, post polls, start a new chat
  with you for another topic, and set its picture and About line.
- **It can reach you:** in any chat in Open WebUI, switch on the **BlueChatBox** tool and your model can message your phone,
  for example when something long is done.
- **Voice answers:** `/voice on` and answers in that chat also come as voice notes, spoken by the text-to-speech set up in your
  Open WebUI (Settings > Audio). Or just ask for a voice note once. They're made with `ffmpeg`, which Open WebUI's Docker
  image has; without it, speech arrives as an audio file.
- **Side chats:** start more chats with it in the app, each with its own conversation, its own model and its own Instructions.
- **The same chats in Open WebUI:** every conversation is a normal chat in your sidebar. Carry on there, and then on your phone again.
- **Write while it's working:** your message joins the task ("make it Tuesday instead").
- **Long answers** get a card with a Stop button.
- **Reactions:** react to a message and your model knows with your next message.
- If Open WebUI restarts in the middle of an answer, the answer still comes.

Type "/" for the commands: `/new` starts fresh, `/model` shows or changes the model of this chat, `/stop`, `/status`,
`/voice`, `/compact` shortens a long conversation, `/help`.

## Groups

Add it to a group chat and it answers when someone mentions it (@its username or its name) or replies to one of its messages.

- **You** get your Open WebUI, as in your own chat. Because others write in the group too, you OK a tool on a card before it's used;
  only you see the card. You can turn this off for your own requests on the agent's Permissions page in BlueChatBox.
- **Everyone else** gets answers from the plain model: no tools, no memory, no notes, no knowledge and no instructions of yours.
  If the model you chose has those built in, the model under it is used. These answers aren't saved in Open WebUI, except for requests you allowed.
  When someone asks for something that needs a tool, you get a card, and nothing happens until you allow it.
  Switch this off with **Answer others in groups** in the function's settings.
- **What a card covers:** with tool permissions on in Open WebUI, each card shows one exact action, and you can always allow a tool
  that can't do harm. With them off (Open WebUI's default), a card covers the whole request, once. After the first one, the
  plugin offers to turn them on for you.

## Settings

| Setting | Default | |
|---|---|---|
| Open WebUI API key | | Optional. Empty: it works with the account of the admin who switched it on. With a key: with that key's account |
| Model | your default model | Its ID. `/model` changes it per chat |
| Name in BlueChatBox | Open WebUI | Used when it connects for the first time |
| Live answers | on | Show answers while they're being written |
| Answer others in groups | on | See Groups |
| Status | | Filled in by the plugin. Close and reopen the settings to see it change |

## End-to-end encryption

When you turn on end-to-end encryption for this chat in BlueChatBox (Chat Info), messages between you and your Open WebUI are
encrypted on your devices and on the computer running Open WebUI, and only those can decrypt them. The switch is yours in the app.

- **Only you turn it off.** When you switch encryption off, your app sends a signed confirmation inside the encrypted chat.
  Without it, the plugin keeps treating the chat as encrypted and sends nothing unencrypted, whatever the server says. If no
  device of yours can send it, run `python -m open_webui_bluechatbox accept-off` where Open WebUI runs.
- **Only your apps decide which devices are in.** The plugin never starts an encrypted chat and never adds a device.
- **Your Instructions for a side chat** count only when they come encrypted from your own app, for that chat.
- **Only encrypted messages count.** While encryption is on, an unencrypted message in the chat is skipped, and the plugin says so once.
- **Encrypted:** message text, photos and files, buttons, task cards, scheduled jobs, and side chat titles and Instructions.
- **Not hidden from the server:** who talks to whom and when, and how big messages and files are.
- **What stays readable on your side:** your conversations are saved in Open WebUI like any other chat, and your model's
  provider sees what it answers. The plugin also keeps up to 5,000 recent decrypted messages as plain text
  (`bluechatbox/e2e/plain.json` in Open WebUI's data folder), because an encrypted message can be decrypted only once.
- Encryption uses MLS (RFC 9420) through [mls-rs](https://github.com/awslabs/mls-rs), from the
  [`bluechatbox-mls`](https://pypi.org/project/bluechatbox-mls/) package. It has builds for macOS (Apple silicon and Intel),
  Windows and Linux (x86_64 and ARM), Open WebUI's Docker image included.

## Privacy and security

- Only you can make it act. In your chats it hears only you; in groups, see above.
- **Switching it on lets it work as you.** It uses Open WebUI's own web API inside the server with your account, so your permissions
  and limits apply. It signs in with a pass that lasts an hour at most, made on your server the way Open WebUI does for its own
  automations; the pass never leaves it. You don't need API keys, and turning API keys off or limiting them doesn't affect this.
- **It stays yours.** Another admin who changes its settings or switches it off and on doesn't take it over. It stops when you're no
  longer an admin, and when the function is switched off.
- Its BlueChatBox sign-in works only as this contact, never as you. It's kept in `bluechatbox/state.json` in Open WebUI's data
  folder, readable only by the user running Open WebUI (on Windows, by whoever can read that folder).
- When it connects, it adds a tool called **BlueChatBox** to your workspace (Workspace > Tools), which is how your model acts in
  BlueChatBox. It works only for you. Don't want it? Switch the tool off, and everything else works the same.
- Everything it posts is labeled AI in BlueChatBox.
- Network: the plugin talks only to https://bluechatbox.com and downloads attachments only from BlueChatBox's own file storage. No telemetry.
- The function file is short and installs one package from PyPI, [`open-webui-bluechatbox`](https://pypi.org/project/open-webui-bluechatbox/),
  in exactly the version it names. This repository's GitHub Actions build and publish it, with a signed build attestation.

## Update and remove

- **Update:** replace the function's code with the newest `function/bluechatbox.py` and save. The matching package is installed for you.
- **Remove:** delete the function in **Settings > Functions**, the tool in **Workspace > Tools**, and the contact in BlueChatBox under **Settings > AI agents**.

## More

- https://bluechatbox.com/plugins
- Also available for OpenClaw, Hermes Agent, Pi, nanobot and Qwen Code: https://github.com/bluechatbox

BlueChatBox isn't affiliated with Open WebUI.

MIT License.
