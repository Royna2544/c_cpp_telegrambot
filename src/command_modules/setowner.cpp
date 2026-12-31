#include <api/CommandModule.hpp>
#include <api/TgBotApi.hpp>
#include <database/bot/TgBotDatabaseImpl.hpp>

DECLARE_COMMAND_HANDLER(setowner) {
    auto* impl = provider->database.get();
    if (impl->getOwnerUserId()) {
        LOG(WARNING) << "#setowner rejected: owner already set";
        return;
    }
    if (!message->has<MessageAttrs::ExtraText>() ||
        !provider->auth->isOwnerSetupCode(
            message->get<MessageAttrs::ExtraText>())) {
        LOG(WARNING) << "#setowner rejected: missing or wrong setup code";
        api->sendReplyMessage(message->message(),
                              res->get(Strings::OWNER_SETUP_CODE_NEEDED));
        return;
    }
    switch (impl->claimOwnerUserId(message->get<MessageAttrs::User>()->id)) {
        case DatabaseBase::OwnerClaimResult::OK:
            api->sendReplyMessage(message->message(),
                                  res->get(Strings::BOT_OWNER_SET));
            break;
        case DatabaseBase::OwnerClaimResult::ALREADY_SET:
            LOG(WARNING) << "#setowner rejected: owner already set";
            break;
        case DatabaseBase::OwnerClaimResult::BACKEND_ERROR:
            api->sendReplyMessage(message->message(),
                                  res->get(Strings::BACKEND_ERROR));
            break;
    }
}

extern "C" DYN_COMMAND_EXPORT const struct DynModule DYN_COMMAND_SYM = {
    .flags = DynModule::Flags::HideDescription,
    .name = "setowner",
    .description = "Claim a bot without owner, with the code from its log",
    .function = COMMAND_HANDLER_NAME(setowner),
};
