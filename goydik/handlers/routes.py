"""Telegram routing order, including pre-processing groups."""
from telegram import BotCommand
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, MessageReactionHandler, filters

from goydik.handlers import analytics, export
from goydik.handlers.chat import ChatHandlers
from goydik.handlers.common import BasicHandlers, show_id
from goydik.handlers.groups import TAG_ALL, GroupHandlers
from goydik.handlers.joke_admin import COMMANDS, JokeAdmin
from goydik.handlers.joke_menu import CALLBACK, JokeMenu
from goydik.handlers.media import MediaHandlers, MediaQueue
from goydik.handlers.memory import COMMANDS as MEMORY_COMMANDS


async def set_commands(app: Application):
    # The menu next to the input field in Telegram
    await app.bot.set_my_commands([
        BotCommand("gif", "Сделать гифку из картинки, видео или ссылки"),
        BotCommand("video", "Прислать видео по ссылке"),
        BotCommand("goydik", "Спросить Гойдика"),
        BotCommand("briefly", "Кратко пересказать переписку в группе"),
        BotCommand("inc", "Сообщить о проблеме"),
        BotCommand("help", "Что умеет бот"),
    ])


def register(app: Application, *, basic: BasicHandlers, group: GroupHandlers,
             chat: ChatHandlers, media: MediaHandlers, admin: JokeAdmin,
             reports: analytics.AnalyticsHandlers, exports: export.ExportHandlers):
    jobs = MediaQueue()
    menu = JokeMenu(admin)
    # Only new messages. Without this the bot would also answer posts in the incidents
    # channel and crash on edited messages (update.message is None there)
    new_msg = filters.UpdateType.MESSAGE
    private = new_msg & filters.ChatType.PRIVATE
    groups = new_msg & filters.ChatType.GROUPS
    mention = filters.Entity("mention") | filters.CaptionEntity("mention")
    tag_all_filter = filters.Regex(TAG_ALL) | filters.CaptionRegex(TAG_ALL)

    # Group -1 runs before the handlers below and doesn't stop them
    edits = filters.UpdateType.EDITED_MESSAGE & filters.ChatType.GROUPS
    app.add_handler(MessageHandler(groups | edits, group.record_group_message), group=-1)
    # Capture feedback independently of whether the bot answers, stays silent or fails.
    app.add_handler(MessageHandler((groups | edits) & filters.REPLY & filters.TEXT,
                                   chat.reply_feedback), group=-2)

    app.add_handler(MessageHandler(private & filters.TEXT, menu.handle_text), group=-2)
    settings = chat.settings
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND,
                                   admin.protect(settings.edited_text)), group=-3)
    app.add_handler(MessageHandler(groups & filters.ANIMATION, chat.observe_animation), group=1)
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, admin.protect(settings.observe_event)), group=1)
    app.add_handler(MessageReactionHandler(chat.reaction,
                                           message_reaction_types=MessageReactionHandler.MESSAGE_REACTION))
    app.add_handler(CommandHandler(MEMORY_COMMANDS, admin.protect(settings.command), filters=private))
    app.add_handler(CommandHandler("gif_save", admin.protect(chat.save_gif), filters=private))
    app.add_handler(CallbackQueryHandler(admin.protect(settings.callback), pattern=r"^mem:[a-f0-9]{16}:(yes|no|edit)$"))
    app.add_handler(CallbackQueryHandler(menu.handle_callback, pattern=CALLBACK))
    app.add_handler(CommandHandler(tuple(analytics.COMMANDS), reports.command, filters=private))
    app.add_handler(CallbackQueryHandler(reports.callback, pattern=analytics.CALLBACK))
    app.add_handler(CommandHandler("reaction_status", reports.reaction_status, filters=private))
    app.add_handler(CommandHandler("export_learning", exports.send, filters=private))
    app.add_handler(CallbackQueryHandler(exports.send, pattern=export.CALLBACK))
    app.add_handler(CommandHandler(["start", "help"], basic.start, filters=new_msg))
    app.add_handler(CommandHandler("all", group.tag_all, filters=groups))
    app.add_handler(CommandHandler("briefly", group.briefly_command, filters=private | groups))
    app.add_handler(CommandHandler("gif", jobs.wrap(media.gif_command), filters=new_msg))
    app.add_handler(CommandHandler("video", jobs.wrap(media.video_command), filters=new_msg))
    app.add_handler(CommandHandler(["goydik", "g"], chat.goydik_command, filters=new_msg))
    app.add_handler(CommandHandler("inc", basic.report_incident, filters=new_msg))
    app.add_handler(CommandHandler("jokes", menu.open_menu, filters=private))
    app.add_handler(CommandHandler(COMMANDS, admin.handle, filters=private))
    app.add_handler(CommandHandler("id", show_id, filters=private | filters.UpdateType.CHANNEL_POST))
    media_filter = (
        filters.PHOTO | filters.ANIMATION | filters.VIDEO | filters.VIDEO_NOTE
        | filters.Sticker.ALL | filters.Document.ALL
    )
    link = filters.Entity("url") | filters.Entity("text_link")
    standalone_url = filters.Entity("url") & filters.Regex(r"^\s*\S+\s*$")
    app.add_handler(MessageHandler(groups & tag_all_filter & ~filters.COMMAND, group.tag_all))
    app.add_handler(MessageHandler(groups & standalone_url, jobs.wrap(media.handle_link, silent=True)))
    # One handler for tags and replies: both may come in one message, and only the first
    # matching handler of a group runs
    app.add_handler(MessageHandler(groups & (mention | filters.REPLY) & ~filters.COMMAND, chat.group_goydik))
    app.add_handler(MessageHandler(private & media_filter, jobs.wrap(media.handle_media)))
    app.add_handler(MessageHandler(private & link & ~filters.COMMAND, jobs.wrap(media.handle_link)))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, chat.private_text))
    app.add_handler(MessageHandler(private & ~filters.COMMAND, basic.start))
