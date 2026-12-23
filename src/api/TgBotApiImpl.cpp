#include <absl/log/log.h>
#include <absl/strings/match.h>
#include <absl/strings/strip.h>
#include <dlfcn.h>
#include <fmt/chrono.h>
#include <fmt/format.h>
#include <fmt/ranges.h>
#include <trivial_helpers/_tgbot.h>

#include <CommandLine.hpp>
#include <ConfigManager.hpp>
#include <DurationPoint.hpp>
#include <GitBuildInfo.hpp>
#include <api/AuthContext.hpp>
#include <api/CommandModule.hpp>
#include <api/MessageExt.hpp>
#include <api/TgBotApiImpl.hpp>
#include <api/Utils.hpp>
#include <api/components/ChatJoinRequest.hpp>
#include <api/components/ModuleManagement.hpp>
#include <api/components/OnAnyMessage.hpp>
#include <api/components/OnCallbackQuery.hpp>
#include <api/components/OnInlineQuery.hpp>
#include <api/components/OnMyChatMember.hpp>
#include <api/components/ReactionsProvider.hpp>
#include <api/components/Restart.hpp>
#include <api/components/UnknownCommand.hpp>
#include <array>
#include <chrono>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <libos/libsighandler.hpp>
#include <limits>
#include <memory>
#include <nlohmann/json.hpp>
#include <set>
#include <string>
#include <string_view>
#include <thread>
#include <utility>

#include "RefLock.hpp"
#include "tgbot/Logger.h"
#include "tgbot/types/ChatMember.h"

#ifdef TGBOTCPP_ENABLE_CPPTRACE
#include <cpptrace/cpptrace.hpp>
#endif

template <>
struct fmt::formatter<CommandModule::Info::Type> : formatter<std::string_view> {
    // parse is inherited from formatter<string_view>.
    auto format(CommandModule::Info::Type c, format_context& ctx) const
        -> format_context::iterator {
        string_view name = "unknown";
        switch (c) {
            case CommandModule::Info::Type::SharedLib:
                name = "SharedLib";
                break;
            case CommandModule::Info::Type::Lua:
                name = "Lua";
                break;
            default:
                break;
        }
        return formatter<string_view>::format(name, ctx);
    }
};

bool TgBotApiImpl::validateValidArgs(const CommandModule::Info* module,
                                     MessageExt::Ptr message) {
    if (!module->valid_args.enabled) {
        return true;  // No validation needed.
    }
    bool check_argc = module->valid_args.counts != 0;

    // Try to split them.
    const std::vector<std::string>& args =
        message->get<MessageAttrs::ParsedArgumentsList>();

    if (check_argc) {
        std::set<int> valid_argc =
            DynModule::fromArgCountMask(module->valid_args.counts);

        const int in_args_size = static_cast<int>(args.size());
        // Check if the number of arguments matches the expected.
        if (!valid_argc.contains(in_args_size)) {
            std::vector<std::string> strings;
            strings.emplace_back("Invalid number of arguments. Expected");
            if (in_args_size < *valid_argc.begin()) {
                strings.emplace_back(
                    fmt::format("at least {}", *valid_argc.begin()));
            } else if (in_args_size > *valid_argc.rbegin()) {
                strings.emplace_back(
                    fmt::format("at most {}", *valid_argc.rbegin()));
            } else {
                strings.emplace_back(
                    fmt::format("one of {}", fmt::join(valid_argc, ",")));
            }
            strings.emplace_back(
                fmt::format("arguments. But got {}.", args.size()));

            if (!module->valid_args.usage.empty()) {
                strings.emplace_back(
                    fmt::format("Usage: {}", module->valid_args.usage));
            }
            sendReplyMessage(message->message(),
                             fmt::format("{}", fmt::join(strings, " ")));
            return false;
        }
    }

    return true;
}

bool TgBotApiImpl::isMyCommand(const MessageExt::Ptr& message) const {
    const auto botCommand = message->get<MessageAttrs::BotCommand>();
    const auto target = botCommand.target;
    if (target != getBotUser()->username && !target.empty()) {
        DLOG(INFO) << "Ignore mismatched target: " << std::quoted(target);
        return false;
    }
    return true;
}

bool TgBotApiImpl::authorized(
    const MessageExt::Ptr& message, const std::string_view commandName,
    AuthContext::AccessLevel flags,
    const AuthContext::MessageAgePolicy agePolicy) const {
    const auto authRet =
        _auth->isAuthorized(message->message(), flags, agePolicy);
    if (authRet) {
        return true;
    }
    // Unauthorized user, don't run the command.
    if (message->has<MessageAttrs::User>()) {
        LOG(INFO) << fmt::format("Unauthorized command {} from {}", commandName,
                                 message->get<MessageAttrs::User>());
        switch (authRet.result.second) {
            case AuthContext::Result::Reason::Unknown:
                LOG(INFO) << "Reason: Unknown";
                break;
            case AuthContext::Result::Reason::MessageTooOld:
                LOG(INFO) << "Reason: Message is too old";
                break;
            case AuthContext::Result::Reason::ForbiddenUser:
                LOG(INFO) << "Reason: Forbidden user (Blacklisted)";
                break;
            case AuthContext::Result::Reason::PermissionDenied:
                LOG(INFO) << "Reason: Permission denied (Not in whitelist)";
                break;
            case AuthContext::Result::Reason::UserIsBot:
                LOG(INFO) << "Reason: Is a bot";
                break;
            default:
                break;
        }
    }
    return false;
}

std::shared_ptr<MessageExt> TgBotApiImpl::prepareCommand(
    const std::string& command, const AuthContext::AccessLevel authflags,
    CommandModule* module, Message::Ptr message,
    const AuthContext::MessageAgePolicy agePolicy) {
    if (module == nullptr || !module->isLoaded()) {
        LOG(INFO) << "Command module is unavailable: " << command;
        return {};
    }

    SplitMessageText how = module->info.valid_args.enabled
                               ? module->info.valid_args.split_type
                               : SplitMessageText::None;
    auto ext = std::make_shared<MessageExt>(std::move(message), how);

    if (!isMyCommand(ext.get())) {
        return {};
    }

    if (!authorized(ext.get(), command, authflags, agePolicy)) {
        return {};
    }

    // Validate before reserving quota. ModuleManagement commits the rate-limit
    // reservation only after it knows the bounded command queue has capacity.
    if (!validateValidArgs(&module->info, ext.get())) {
        return {};
    }
    return ext;
}

void TgBotApiImpl::commandHandler(const std::string& command,
                                  CommandModule* module,
                                  const std::shared_ptr<MessageExt>& ext) {
    auto lock = _refLock->acquireShared();

    [[maybe_unused]] MilliSecondDP dp;
    module->info.function(this, ext.get(),
                          _loader->at(ext->get<MessageAttrs::Locale>()),
                          _provider);
    if constexpr (buildinfo::isDebugBuild()) {
        DLOG(INFO) << fmt::format("Executing cmd {} took {} ({})", command,
                                  dp.get(), module->info.module_type);
    }
}

void TgBotApiImpl::addCommandListener(CommandListener* listener) {
    _listeners.emplace_back(listener);
}

bool TgBotApiImpl::unloadCommand(const std::string& command) {
    return kModuleLoader && kModuleLoader->unload(command);
}

bool TgBotApiImpl::reloadCommand(const std::string& command) {
    return kModuleLoader && kModuleLoader->reload(command);
}

bool TgBotApiImpl::invokeCommand(const std::string& command,
                                 Message::Ptr message, std::string payload) {
    if (!payload.empty()) {
        auto forwarded = std::make_shared<Message>(*message);
        forwarded->text = std::move(payload);
        forwarded->entities.reset();
        message = std::move(forwarded);
    }
    return kModuleLoader && kModuleLoader->invoke(command, std::move(message));
}

std::optional<TgBotApi::WorkId> TgBotApiImpl::submitCommandWork(
    std::string_view owner, WorkClass workClass, CancellableWork work,
    WorkOptions options) {
    if (!kModuleLoader)
        return std::nullopt;
    return kModuleLoader->submitWork(owner, workClass, std::move(work),
                                     options);
}

bool TgBotApiImpl::cancelCommandWork(std::string_view owner, WorkId id) {
    return kModuleLoader && kModuleLoader->cancelWork(owner, id);
}

void TgBotApiImpl::onAnyMessage(const AnyMessageCallback& callback) {
    onAnyMessageImpl->onAnyMessage(callback);
}

TgBotApi::CallbackSubscription::Ptr TgBotApiImpl::subscribeAnyMessage(
    const AnyMessageCallback& callback) {
    if (!onAnyMessageImpl) {
        return {};
    }
    return onAnyMessageImpl->subscribeAnyMessage(callback);
}

void TgBotApiImpl::onAnyMessageForCommand(const std::string_view command,
                                          const AnyMessageCallback& callback) {
    onAnyMessageImpl->onAnyMessage(callback, std::string(command));
}

void TgBotApiImpl::removeAnyMessageCallbacksForCommand(
    const std::string_view command) {
    if (onAnyMessageImpl) {
        onAnyMessageImpl->removeCallbacksForCommand(command);
    }
}

void TgBotApiImpl::onCallbackQuery(
    std::string command,
    TgBot::EventBroadcaster::CallbackQueryListener listener) {
    onCallbackQueryImpl->onCallbackQuery(std::move(command),
                                         std::move(listener));
}

void TgBotApiImpl::onEditedMessage(
    TgBot::EventBroadcaster::MessageListener listener) {
    getEvents().onEditedMessage(listener);
}

TgBotApi::CallbackSubscription::Ptr TgBotApiImpl::subscribeEditedMessage(
    TgBot::EventBroadcaster::MessageListener listener) {
    if (!onAnyMessageImpl) {
        return {};
    }
    return onAnyMessageImpl->subscribeEditedMessage(std::move(listener));
}

void TgBotApiImpl::addInlineQueryKeyboard(
    InlineQuery query, TgBot::InlineQueryResult::Ptr result) {
    onInlineQueryImpl->add(std::move(query), std::move(result));
}

void TgBotApiImpl::addInlineQueryKeyboard(InlineQuery query,
                                          InlineCallback result) {
    onInlineQueryImpl->add(std::move(query), std::move(result));
}

void TgBotApiImpl::removeInlineQueryKeyboard(const std::string_view key) {
    onInlineQueryImpl->remove(key);
}

void TgBotApiImpl::startPoll() {
    // No listener is running at this point.
    restartCommand->restartIfRequested();
    _longPoll->start();
}

namespace {
void handleTgBotApiEx(const TgBot::TgException& ex) {
    switch (ex.errorCode) {
        case TgBot::TgException::ErrorCode::BadRequest: {
            if (absl::StrContains(ex.what(), "FORUM_CLOSED")) {
                LOG(WARNING) << "Forum closed. Skipping message.";
                return;
            }
            if (absl::StrContains(ex.what(), "message is not modified")) {
                LOG(WARNING) << "Capturing message not modified.";
                return;
            }
            // Intentional fallthrough for other BadRequest errors
            [[fallthrough]];
        }
        default:
            break;
    }
    LOG(ERROR) << "TgBotAPI exception: " << ex.what();
#ifdef TGBOTCPP_ENABLE_CPPTRACE
    cpptrace::generate_trace().print();
#endif
    throw;
}

constexpr bool kDisableNotifications = false;
}  // namespace

Message::Ptr TgBotApiImpl::sendMessage_impl(
    ChatId chatId, const std::string_view text,
    ReplyParametersExt::Ptr replyParameters, GenericReply::Ptr replyMarkup,
    const TgBot::Api::ParseMode parseMode) const {
    try {
        return getApi().sendMessage(chatId, text, globalLinkOptions,
                                    replyParameters, std::move(replyMarkup),
                                    parseMode, kDisableNotifications, {},
                                    ReplyParamsToMsgTid{replyParameters});

    } catch (const TgBot::TgException& ex) {
        handleTgBotApiEx(ex);
        return nullptr;
    }
}

Message::Ptr TgBotApiImpl::sendAnimation_impl(
    ChatId chatId, std::variant<InputFile::Ptr, std::string> animation,
    const std::string_view caption, ReplyParametersExt::Ptr replyParameters,
    GenericReply::Ptr replyMarkup, const ParseMode parseMode) const {
    try {
        return getApi().sendAnimation(chatId, animation, {}, {}, {}, {},
                                      caption, replyParameters, replyMarkup,
                                      parseMode, kDisableNotifications, {},
                                      ReplyParamsToMsgTid{replyParameters});
    } catch (const TgBot::TgException& ex) {
        handleTgBotApiEx(ex);
        return nullptr;
    }
}

Message::Ptr TgBotApiImpl::sendSticker_impl(
    ChatId chatId, std::variant<InputFile::Ptr, std::string> sticker,
    ReplyParametersExt::Ptr replyParameters) const {
    getApi().sendChatAction(chatId, TgBot::Api::ChatAction::choose_sticker,
                            ReplyParamsToMsgTid{replyParameters});
    try {
        return getApi().sendSticker(
            chatId, sticker, replyParameters, nullptr, kDisableNotifications,
            ReplyParamsToMsgTid{replyParameters}, {}, "👍");
    } catch (const TgBot::TgException& ex) {
        handleTgBotApiEx(ex);
        return nullptr;
    }
}

Message::Ptr TgBotApiImpl::editMessage_impl(
    const Message::Ptr& message, const std::string_view newText,
    const TgBot::InlineKeyboardMarkup::Ptr& markup,
    const ParseMode parseMode) const {
    DCHECK_NE(message, nullptr);
    try {
        return getApi().editMessageText(newText, message->chat->id,
                                        message->messageId, {}, parseMode,
                                        globalLinkOptions, markup);
    } catch (const TgBot::TgException& ex) {
        handleTgBotApiEx(ex);
        return nullptr;
    }
}

Message::Ptr TgBotApiImpl::editMessageMarkup_impl(
    const StringOrMessage& message, const GenericReply::Ptr& markup) const {
    try {
        return std::visit(
            [=, this](auto&& arg) {
                using T = std::decay_t<decltype(arg)>;
                if constexpr (std::is_same_v<T, Message::Ptr>) {
                    DCHECK_NE(arg, nullptr);
                    return getApi().editMessageReplyMarkup(
                        arg->chat->id, arg->messageId, {}, markup);
                } else if constexpr (std::is_same_v<T, std::string>) {
                    return getApi().editMessageReplyMarkup({}, {}, arg, markup);
                }
                LOG(WARNING) << "No-op editMessageReplyMarkup";
                return Message::Ptr();
            },
            message);
    } catch (const TgBot::TgException& ex) {
        handleTgBotApiEx(ex);
        return nullptr;
    }
}

MessageId TgBotApiImpl::copyMessage_impl(
    ChatId fromChatId, MessageId messageId,
    ReplyParametersExt::Ptr replyParameters) const {
    const auto ret = getApi().copyMessage(
        fromChatId, fromChatId, messageId, {}, {}, {}, kDisableNotifications,
        replyParameters, nullptr, {}, ReplyParamsToMsgTid{replyParameters});
    if (ret) {
        return ret->messageId;
    }
    return 0;
}

void TgBotApiImpl::deleteMessage_impl(const Message::Ptr& message) const {
    DCHECK_NE(message, nullptr);
    getApi().deleteMessage(message->chat->id, message->messageId);
}

void TgBotApiImpl::deleteMessages_impl(
    ChatId chatId, const std::vector<MessageId>& messageIds) const {
    getApi().deleteMessages(chatId, messageIds);
}

void TgBotApiImpl::restrictChatMember_impl(
    ChatId chatId, UserId userId, TgBot::ChatPermissions::Ptr permissions,
    std::chrono::system_clock::time_point untilDate) const {
    DCHECK_NE(permissions, nullptr);
    getApi().restrictChatMember(chatId, userId, permissions, untilDate);
}

Message::Ptr TgBotApiImpl::sendDocument_impl(
    ChatId chatId, FileOrString document, const std::string_view caption,
    ReplyParametersExt::Ptr replyParameters, GenericReply::Ptr replyMarkup,
    const ParseMode parseMode) const {
    getApi().sendChatAction(chatId, TgBot::Api::ChatAction::upload_document,
                            ReplyParamsToMsgTid{replyParameters});
    return getApi().sendDocument(chatId, std::move(document), {}, caption,
                                 replyParameters, replyMarkup, parseMode,
                                 kDisableNotifications, {}, {},
                                 ReplyParamsToMsgTid{replyParameters});
}

Message::Ptr TgBotApiImpl::sendPhoto_impl(
    ChatId chatId, FileOrString photo, const std::string_view caption,
    ReplyParametersExt::Ptr replyParameters, GenericReply::Ptr replyMarkup,
    const ParseMode parseMode) const {
    getApi().sendChatAction(chatId, TgBot::Api::ChatAction::upload_photo,
                            ReplyParamsToMsgTid{replyParameters});
    return getApi().sendPhoto(chatId, photo, caption, replyParameters,
                              replyMarkup, parseMode, kDisableNotifications, {},
                              ReplyParamsToMsgTid{replyParameters});
}

Message::Ptr TgBotApiImpl::sendVideo_impl(
    ChatId chatId, FileOrString video, const std::string_view caption,
    ReplyParametersExt::Ptr replyParameters, GenericReply::Ptr replyMarkup,
    const ParseMode parseMode) const {
    getApi().sendChatAction(chatId, TgBot::Api::ChatAction::upload_video,
                            ReplyParamsToMsgTid{replyParameters});
    return getApi().sendVideo(chatId, video, {}, {}, {}, {}, {}, caption,
                              replyParameters, replyMarkup, parseMode,
                              kDisableNotifications, {},
                              ReplyParamsToMsgTid{replyParameters});
}

Message::Ptr TgBotApiImpl::sendDice_impl(ChatId chatId) const {
    static constexpr std::array<std::string_view, 6> dices = {"🎲", "🎯", "🏀",
                                                              "⚽", "🎳", "🎰"};

    return getApi().sendDice(
        chatId, kDisableNotifications, nullptr, nullptr,
        dices[_provider->random->generate(dices.size() - 1)]);
}

StickerSet::Ptr TgBotApiImpl::getStickerSet_impl(
    const std::string_view setName) const {
    return getApi().getStickerSet(setName);
}

bool TgBotApiImpl::createNewStickerSet_impl(
    std::int64_t userId, const std::string_view name,
    const std::string_view title,
    const std::vector<InputSticker::Ptr>& stickers,
    Sticker::Type stickerType) const {
    return getApi().createNewStickerSet(userId, name, title, stickers,
                                        stickerType);
}

File::Ptr TgBotApiImpl::uploadStickerFile_impl(
    std::int64_t userId, InputFile::Ptr sticker,
    const TgBot::Api::StickerFormat stickerFormat) const {
    DCHECK_NE(sticker, nullptr);
    return getApi().uploadStickerFile(userId, sticker, stickerFormat);
}

struct ErrorOutput {
    bool ok;
    int error_code;
    std::string description;
};

NLOHMANN_DEFINE_TYPE_NON_INTRUSIVE(ErrorOutput, ok, error_code, description);

bool TgBotApiImpl::downloadFile_impl(const std::filesystem::path& destfilename,
                                     const std::string_view fileid) const {
    return downloadFileWithinLimit_impl(
        destfilename, fileid, std::numeric_limits<std::uintmax_t>::max());
}

bool TgBotApiImpl::downloadFileWithinLimit_impl(
    const std::filesystem::path& destfilename, const std::string_view fileid,
    std::uintmax_t maxBytes) const {
    const auto file = getApi().getFile(fileid);
    if (!file) {
        LOG(INFO) << "File " << fileid << " not found in Telegram servers.";
        return false;
    }
    if (file->fileSize &&
        (*file->fileSize < 0 ||
         static_cast<std::uintmax_t>(*file->fileSize) > maxBytes)) {
        LOG(INFO) << "Refusing oversized Telegram file " << fileid;
        return false;
    }
    if (!file->filePath) {
        LOG(INFO) << "Cannot retrieve filePath";
        return false;
    }
    // Download the file
    DLOG(INFO) << "Downloading file " << fileid
               << " from path: " << *file->filePath;

    std::string buffer =
        getApi().downloadFile(*file->filePath, {}, _apiServerLocalMapper);
    if (buffer.empty()) {
        LOG(INFO) << "Failed to download file " << fileid;
        return false;
    }
    if (buffer.size() > maxBytes) {
        LOG(INFO) << "Downloaded Telegram file " << fileid
                  << " exceeds the configured byte limit";
        return false;
    }

    if (absl::StartsWith(buffer, "{\"ok\":false")) {
        // Telegram API error
        try {
            auto errorOutput = nlohmann::json::parse(buffer).get<ErrorOutput>();
            LOG(ERROR) << "Telegram API error while downloading file: "
                       << errorOutput.description
                       << " (code: " << errorOutput.error_code << ")";
        } catch (const std::exception& e) {
            LOG(ERROR) << "Failed to parse Telegram API error response: "
                       << e.what();
        }
        return false;
    }

    // Save the file to a file on disk
    std::fstream ofs(destfilename, std::ios::binary | std::ios::out);
    if (!ofs.is_open()) {
        LOG(ERROR) << "Failed to open file for writing: " << destfilename;
        return false;
    }
    ofs.write(buffer.data(), buffer.size());
    ofs.close();
    if (!ofs) {
        LOG(ERROR) << "Failed to write downloaded file " << fileid << " to "
                   << destfilename;
        std::error_code ignored;
        (void)std::filesystem::remove(destfilename, ignored);
        return false;
    }
    LOG(INFO) << "Downloaded file " << fileid << " to " << destfilename;
    return true;
}

User::Ptr TgBotApiImpl::getBotUser_impl() const {
    const static bool s = [this] {
        me = getApi().getMe();
        return true;
    }();
    return me;
}

bool TgBotApiImpl::pinMessage_impl(Message::Ptr message) const {
    DCHECK_NE(message, nullptr);
    return getApi().pinChatMessage(message->chat->id, message->messageId,
                                   kDisableNotifications);
}

bool TgBotApiImpl::unpinMessage_impl(Message::Ptr message) const {
    DCHECK_NE(message, nullptr);
    return getApi().unpinChatMessage(message->chat->id, message->messageId);
}

bool TgBotApiImpl::banChatMember_impl(const Chat::Ptr& chat,
                                      const User::Ptr& user) const {
    DCHECK_NE(chat, nullptr);
    DCHECK_NE(user, nullptr);
    return getApi().banChatMember(chat->id, user->id);
}

bool TgBotApiImpl::unbanChatMember_impl(const Chat::Ptr& chat,
                                        const User::Ptr& user) const {
    DCHECK_NE(chat, nullptr);
    DCHECK_NE(user, nullptr);
    return getApi().unbanChatMember(chat->id, user->id);
}

TgBot::ChatMember::Ptr TgBotApiImpl::getChatMember_impl(ChatId chat,
                                                        UserId user) const {
    return getApi().getChatMember(chat, user);
}

void TgBotApiImpl::setDescriptions_impl(
    const std::optional<std::string_view> description,
    const std::optional<std::string_view> shortDescription) const {
    if (description)
        getApi().setMyDescription(description);
    if (shortDescription)
        getApi().setMyShortDescription(shortDescription);
}

bool TgBotApiImpl::setMessageReaction_impl(
    const ChatId chatid, const MessageId message,
    const std::vector<ReactionType::Ptr>& reaction, bool isBig) const {
    return getApi().setMessageReaction(chatid, message, reaction, isBig);
}

bool TgBotApiImpl::answerCallbackQuery_impl(
    const std::string_view callbackQueryId, const std::string_view text,
    bool showAlert) const {
    return getApi().answerCallbackQuery(callbackQueryId, text, showAlert);
}

TgBot::UserProfilePhotos::Ptr TgBotApiImpl::getUserProfilePhotos_impl(
    const UserId userId) const {
    return getApi().getUserProfilePhotos(userId, 0, 1);
}

TgBot::Chat::Ptr TgBotApiImpl::getChat_impl(ChatId chatId) const {
    return getApi().getChat(chatId);
}

class ABsllogSink : public TgBot::Logger {
   public:
    void log(TgBot::LogLevel level, const std::string& message) override {
        switch (level) {
            case TgBot::LogLevel::Trace:
            case TgBot::LogLevel::Debug:
                DLOG(INFO) << message;
                break;
            case TgBot::LogLevel::Info:
                LOG(INFO) << message;
                break;
            case TgBot::LogLevel::Warning:
                LOG(WARNING) << message;
                break;
            case TgBot::LogLevel::Error:
                LOG(ERROR) << message;
                break;
            case TgBot::LogLevel::Off:
                break;
        }
    }
};

TgBotApiImpl::TgBotApiImpl(const std::string_view token, AuthContext* auth,
                           StringResLoader* loader, Providers* providers,
                           RefLock* refLock)
    : _bot(std::string(token),
           std::make_unique<TgBot::HttplibClient>(std::chrono::minutes(1)),
           providers->config->get(ConfigManager::Configs::TELEGRAM_API_SERVER)
               .value_or("https://api.telegram.org")),
      _auth(auth),
      _loader(loader),
      _provider(providers),
      _rateLimiter(2, std::chrono::seconds(3)),
      _refLock(refLock) {
    // Set custom logger to route tgbot-cpp logs.
    TgBot::setLogger(std::make_shared<ABsllogSink>());

    // Disable link preview by default, as it's rarely used and can cause issues
    // with some messages. It can be enabled in specific messages by passing
    // LinkPreviewOptions with isDisabled=false.
    globalLinkOptions = std::make_shared<TgBot::LinkPreviewOptions>();
    globalLinkOptions->isDisabled = true;
    // Register -> onUnknownCommand
    onUnknownCommandImpl =
        std::make_unique<TgBotApiImpl::OnUnknownCommandImpl>(this);
    // Register -> onAnyMessage
    onAnyMessageImpl = std::make_unique<TgBotApiImpl::OnAnyMessageImpl>(this);
    // Register->onCallbackQuery
    onCallbackQueryImpl =
        std::make_unique<TgBotApiImpl::OnCallbackQueryImpl>(this);
    // Register -> onInlineQuery
    onInlineQueryImpl =
        std::make_unique<TgBotApiImpl::OnInlineQueryImpl>(_auth, this);
    // Register -> ChatJoinRequest
    onChatJoinRequestImpl =
        std::make_unique<TgBotApiImpl::ChatJoinRequestImpl>(this);
    // Register -> OnMyChatMember
    onMyChatMemberImpl =
        std::make_unique<TgBotApiImpl::OnMyChatMemberImpl>(this);
    // Load modules (../lib/glider-modules)
    kModuleLoader = std::make_unique<ModulesManagement>(
        this, providers->cmdline->getPath(FS::PathType::CMD_MODULES));
    // Restart command
    restartCommand = std::make_unique<RestartCommand>(this);
    // Reactions provider
    reactionsProvider = std::make_unique<ReactionsProvider>(this);

    // Log bot info
    LOG(INFO) << "TgBotApiImpl::Ctor BOT username: "
              << getBotUser()->username.value();

    // Set bot description
    getApi().setMyDescription(fmt::format(
        "A C++ written Telegram bot, sources: {}", buildinfo::git::ORIGIN_URL));

    std::string ownerString;
    if (auto owner = _provider->database->getOwnerUserId(); owner) {
        auto chat = getApi().getChat(*owner);
        if (chat->username)
            ownerString = fmt::format(" Owned by @{}.", *chat->username);
    }

    // Set bot short description
    getApi().setMyShortDescription(
        fmt::format("C++ Telegram bot.{} I'm currently hosted on {}",
                    ownerString, buildinfo::OS));

    // Create long poll instance. A pending poll cannot be interrupted, so the
    // timeout is also the longest that a shutdown has to wait for it.
    constexpr std::int32_t kLongPollTimeoutSeconds = 5;
    _longPoll = _bot.createLongPoll(
        {}, kLongPollTimeoutSeconds,
        TgBot::Update::Types::message | TgBot::Update::Types::inline_query |
            TgBot::Update::Types::callback_query |
            TgBot::Update::Types::my_chat_member |
            TgBot::Update::Types::chat_member |
            TgBot::Update::Types::chat_join_request |
            TgBot::Update::Types::edited_message);

    const auto* config = _provider->config.get();

    // Assumption: If the API server is customized, this means custom api server
    // is used.
    if (config->get(ConfigManager::Configs::TELEGRAM_API_SERVER)) {
        auto removePrefix = _provider->config->get(
            ConfigManager::Configs::TELEGRAM_API_SERVER_FILEPATH_REMOVE_PREFIX);
        auto appendPrefix = _provider->config->get(
            ConfigManager::Configs::TELEGRAM_API_SERVER_FILEPATH_APPEND_PREFIX);

        if (removePrefix && appendPrefix) {
            LOG(INFO) << "Setting up API server local file path mapper";
            _apiServerLocalMapper = [removePrefix = std::move(*removePrefix),
                                     appendPrefix = std::move(*appendPrefix)](
                                        const std::string_view filePath) {
                std::string path(filePath);
                DLOG(INFO) << "Original file path: " << path;
                if (!removePrefix.empty() &&
                    absl::StartsWith(path, removePrefix)) {
                    path = absl::StripPrefix(path, removePrefix);
                }
                DLOG(INFO) << "Mapped file path (Before prefixing): " << path;
                auto it = appendPrefix + path;
                DLOG(INFO) << "Mapped file path (After prefixing): " << it;
                return std::move(it);
            };
        }
    }
}

TgBotApiImpl::~TgBotApiImpl() {
    // ModulesManagement drains module-owned callbacks through lifecycle
    // listeners. Destroy it while those listener components are still alive;
    // normal reverse member destruction would otherwise destroy the listener
    // objects first and leave dangling pointers in _listeners.
    kModuleLoader.reset();

    // ReactionsProvider owns a cancellable subscription. Drain its callback
    // before tearing down the dispatcher; subscription tokens owned by
    // external components remain safe even if they outlive this API because
    // their host wrapper state does not retain the dispatcher.
    reactionsProvider.reset();

    // `_bot` is declared after these component pointers and would therefore be
    // destroyed first by the language's normal reverse-member order. Join all
    // remaining callback workers while the Telegram API is still alive.
    onCallbackQueryImpl.reset();
    onAnyMessageImpl.reset();
    onInlineQueryImpl.reset();
    onUnknownCommandImpl.reset();
    onChatJoinRequestImpl.reset();
    onMyChatMemberImpl.reset();
    restartCommand.reset();
}
