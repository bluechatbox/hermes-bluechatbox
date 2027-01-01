# BlueChatBox for Hermes Agent

Chat with your Hermes agent from the BlueChatBox app on iPhone, Android, Mac and the web.

End-to-end encryption, built on MLS, the IETF standard used by modern secure messengers. Turn it on in Chat Info.

Your agent gets its own BlueChatBox account. You approve it from your phone, and it becomes your
contact: a 1-1 chat where you message it like a friend, with photos, files and voice notes in both
directions. It can also message you first, for example with the results of a scheduled job.

## Set up

```bash
hermes plugins install bluechatbox/hermes-bluechatbox --enable
hermes bluechatbox connect
```

`hermes bluechatbox connect` asks for a name for your agent and for your BlueChatBox username or
email. BlueChatBox then sends a request to your phone: tap **Approve**, confirm "Is this you?" in
the terminal, and your agent's chat appears in BlueChatBox.

Hermes takes in a new messenger when its gateway starts, so `connect` then offers to restart the gateway, or to start
it. It never does that without asking, and if Hermes is working on something, Hermes shows you what and asks again.
Your agent says hello once it's ready to answer.

No BlueChatBox account yet? Get the free app at https://bluechatbox.com, or press Enter at the
username prompt and scan the code with your phone, or open the link above it.

The gateway needs to be running for your agent to receive and answer messages, the same as for
Telegram or Discord. Messages you send while it's off are answered when it starts again.

## Commands

- `hermes bluechatbox connect [--name NAME] [--owner USERNAME_OR_EMAIL]` creates your agent and links it to you.
- `hermes bluechatbox status` shows whether it is connected and whether BlueChatBox accepts its sign-in.
- `hermes bluechatbox disconnect` forgets the sign-in on this computer. To delete the agent itself,
  use Settings → AI agents in BlueChatBox.
- `hermes bluechatbox encryption accept-off`: when BlueChatBox shows encryption as off but your app couldn't send its signed confirmation, let this computer send unencrypted again.

## What works

- Text both ways. Replies over 4,000 characters are split into several messages at paragraph breaks.
- Photos, files and voice notes you send reach your agent as files; voice notes are transcribed if
  you have speech-to-text set up in Hermes. One message can hold up to 20 files and 100 MB. Your agent can send images and files up to 10 MB.
- When Hermes speaks a reply (`/voice on`), it arrives as a voice note. That needs `ffmpeg` on the computer running Hermes;
  without it, speech arrives as an audio file you can play.
- Type "/" in the chat to pick one of Hermes's commands or your skills (in app versions that have the list).
- "typing…" shows while your agent works, with what it's doing when it uses a tool ("Searching the web…").
- Your agent can react to your messages with an emoji (the `bluechatbox_react` tool, on for
  BlueChatBox only). Turn it off with `hermes tools`.
- Your agent can send a bug report or a suggestion to the BlueChatBox team (the
  `bluechatbox_report_issue` tool): just ask it to, e.g. "tell BlueChatBox that…". If it runs into a problem
  on its own, it asks you before sending. Up to 5 an hour.
- Buttons: when Hermes asks you to choose (a question with options, an approval, a confirmation like
  `/new`), the choices appear as buttons you can tap. Typing the answer still works.
- Streaming: with `streaming.enabled: true` in your Hermes config, replies appear as they're written
  (one message, updated every few seconds), like on Telegram or Discord.
- Your reactions reach your agent as feedback. A 👍 (or most other emoji) is noted and usually gets
  no reply; a 👎 (or 😠, 😕, 🤦…) gets a short reply offering a fix. Taking a reaction back is ignored.
- When you reply to a specific message, your agent sees which one.
- Cron jobs can deliver to BlueChatBox (`deliver=bluechatbox`), straight to your chat.

## Scheduled jobs

Cron jobs made in your BlueChatBox chats ("remind me every morning at 9…"), or set to deliver to
BlueChatBox, show in your agent's Scheduled list in the app (Chat Info → Scheduled), with when they run
next. From there you can pause, resume or delete them. The list follows changes within a few seconds,
whether the job was changed in the app, by your agent or with `hermes cron`. Jobs for other apps aren't
listed. While end-to-end encryption is on, each job's title and schedule are sent encrypted.

## Groups

Add your agent to a BlueChatBox group and it joins the conversation there.

- It answers when someone mentions it (@its username or its name) or replies to one of its messages.
  Everything else in the group is background it reads with the next message for it, not a request.
- Each person talking to it in a group has their own Hermes conversation there (Hermes's group
  sessions), separate from your private chats.
- Anyone can chat with it and ask it questions. Only your messages can make it act. When someone else
  asks for something that needs a tool (a command, a file change, a web page), Hermes asks for approval
  with its usual approval card, posted in the group, and only you can answer it: the plugin sets
  Hermes's `group_allow_admin_from` to your BlueChatBox user id unless you've set it yourself. You also
  get a short private message saying a card is waiting; it's only a notice, and answers happen on the
  card. Once Hermes settles it, the card is taken down and one line says how it ended (for example
  "✅ Ann allowed it once", "❌ Ann declined it", or no answer in time). If someone else taps the card,
  Hermes refuses and the card is posted again for you. Hermes decides every approval; the plugin never
  answers one. Reading your files, searching,
  your agent's memory, your other chats and scheduled jobs are for you only, even if you'd allow them.
  If Hermes's approvals are off (YOLO mode or `approvals.mode: off`), other people's requests that need
  a tool aren't run.
- Files from your computer go to a group only when you're the one who asked. In a reply to anyone else (or
  when it isn't known who asked, such as a scheduled job), your agent can attach only files from Hermes's
  media cache folders: pictures, audio, video, documents and screenshots Hermes made or received.
- Hermes's own approval questions in a group (for your requests too) appear in the group as the same card.
- Other people can't run Hermes commands there or answer its prompts. They can clear their own
  conversation with it (`/discard` after a restart cut a turn short, or `/reset`).
- Private instructions you give your agent about a group in the app are passed on to it with each message there.

## Long tasks

When a reply takes a while (searching, reading, running tools), a task card appears in the chat after
about 20 seconds: a short title, what the agent is doing right now, the time, and a Stop button. Stop
interrupts the agent, and nothing more from that request is posted. When the reply is ready, the card
shrinks to one line ("✓ Done · 2 min") and the answer arrives as usual. The card's title comes from one
short call to your own model (Hermes's plugin LLM access), or from the opening words of your message.

## Side chats

When BlueChatBox offers side chats on your account (a New Chat button in your agent's chat), you can
have several chats with your agent, one per topic. Each chat is its own Hermes session.

- Start one from the chat header, or long-press a message and choose "Continue in new chat": your
  agent gets that message as the new chat's context.
- A new chat you start is named after your first message; renaming it yourself keeps your name.
- A side chat's Instructions are followed in that chat ("Reply in Spanish here"), also with encryption on.
- Your agent can suggest a new chat for a big topic (the `bluechatbox_new_chat` tool). By default you
  get Move / Stay here buttons first; Chat Info lets you allow it or turn it off.
- A cron job made in a side chat (`deliver=origin`) posts there.
- Clearing a chat starts its session fresh. Deleting a side chat ends its session.

## Tips

- While your agent uses a tool, BlueChatBox shows what it's doing beside the typing dots
  ("Searching the web for…", "Running a command…") instead of a progress message per tool. To also
  get Hermes's progress messages: `hermes config set display.platforms.bluechatbox.tool_progress all`
  (or `verbose`); to keep just the plain dots: `... live_status off`.
- Tested with Hermes v0.19.0 and v0.23.5.

## End-to-end encryption

When you turn on end-to-end encryption for your agent's chat in BlueChatBox (Chat Info), messages between you and your agent are encrypted on your devices and on the computer running Hermes, and only those can decrypt them. The switch is yours in the app; the plugin follows it and can't turn it on or off.
- **One switch for all your chats with your agent:** turning it on or off applies to the main chat and every side chat, including new ones.
- **Only you turn it off.** When you switch encryption off, your app sends your agent a signed confirmation inside the encrypted chat. Without it, this plugin keeps treating the chat as encrypted and sends nothing unencrypted, whatever the server says. If no device of yours can send it (an older app, or every device was replaced), run `hermes bluechatbox encryption accept-off` on the computer running Hermes.
- **Only your apps decide which devices are in.** Your BlueChatBox apps start the encrypted chat and add or remove your devices. This plugin never starts one and never adds a device, so nothing the server lists can be let in from here. A new phone or browser can read the chat once one of your other devices has opened it.
- **Only encrypted messages count.** While encryption is on, your agent acts only on messages it decrypted itself. An unencrypted message that shows up in the chat is skipped, and the agent says so once.
- **Your taps are encrypted too.** Stopping a task, deleting or clearing a chat, and your reactions reach your agent encrypted from your own device while encryption is on. This needs an up-to-date BlueChatBox app.
- **Titles count only when encrypted.** While encryption is on, a side chat's title that arrives unencrypted, or was made for another chat, is ignored. If you sign in on a new device and encryption starts afresh, your agent sends each side chat's title again, encrypted for the new device.
- **Encrypted:** message text, photos and files, buttons and task cards, side-chat titles, and scheduled jobs' titles and schedules.
- **Groups aren't part of it.** The switch covers your own chats with your agent; group chats with other people stay as they are.
- **Not hidden from the server:** who talks to whom and when, and how big messages and files are.
- **Your agent's AI provider still sees what your agent reads**, as with any channel: encryption protects the chat, not what Hermes sends to its model.
- Encryption uses MLS (RFC 9420) through [mls-rs](https://github.com/awslabs/mls-rs), from the [`bluechatbox-mls`](https://pypi.org/project/bluechatbox-mls/) package, which Hermes installs with the plugin. It's built and published by the open-source [bluechatbox/bluechatbox-mls](https://github.com/bluechatbox/bluechatbox-mls) repository, and each file has a signed build attestation (`gh attestation verify <wheel> --repo bluechatbox/bluechatbox-mls`). It has builds for macOS (Apple silicon and Intel) and Linux (x86_64 and ARM). On other computers, such as Windows, Hermes doesn't install it and the plugin works without encryption; it still refuses to send anything to a chat that is encrypted.
- The plugin keeps its encryption keys in `~/.hermes/plugin-data/bluechatbox/e2e/` (readable only by you). The same folder keeps up to 5,000 recent decrypted messages as plain text (`plain.json`), because an encrypted message can be decrypted only once and your agent may need to read it again. Deleting that folder removes those copies too, and the agent becomes a new device; your app adds it back the next time you open the chat (older messages stay unreadable to it).
- The gateway handles encryption. Cron jobs that send to an encrypted chat go through the gateway, so keep it running. When a job's send falls back to Hermes's direct path, the same rule holds: messages and files for an encrypted chat are refused, never sent unencrypted.

## Privacy and security

- Only you can talk to your agent: BlueChatBox lets an Assistant agent chat only with the person who
  approved it, and the plugin also ignores anyone else. `connect` sets `BLUECHATBOX_ALLOWED_USERS`
  to your BlueChatBox user id.
- Everything your agent posts is labeled AI in BlueChatBox.
- The agent's own BlueChatBox sign-in (created by `connect`; it signs in only as this agent, never as you) is stored in `~/.hermes/plugin-data/bluechatbox/state.json` (readable only by you). The
  plugin never sends that file, even if asked to.
- The plugin keeps the agent's sign-in renewed, and uses a lock file next to it so the gateway, cron jobs and
  the `hermes bluechatbox` command never renew it at the same time.
- Long tasks: a reply that runs over about 20 seconds makes one short `ctx.llm` call (your own model) to
  title its task card; Stop interrupts that turn.
- Side chats (only when BlueChatBox turns them on for your account): clearing or deleting a chat in the
  app starts that chat's Hermes session fresh. A new chat's title comes from your own model (Hermes's
  plugin LLM access, one short call) or from your first message's opening words. Small notes about your
  chats (titles it set, open "move to a new chat?" questions) are kept next to the sign-in in `state.json`.
- Network: the plugin talks only to https://bluechatbox.com (its MCP endpoint `/mcp` and token
  endpoint `/agent/token`) and downloads attachments only from BlueChatBox's own file storage. No
  telemetry.

## More

- Guide: https://bluechatbox.com/guides/ai-agent-inbox
- Developer reference: https://bluechatbox.com/auth.md
- Also available for OpenClaw: https://github.com/bluechatbox/openclaw-bluechatbox

MIT License.
