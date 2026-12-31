#include <absl/log/log.h>
#include <absl/strings/match.h>
#include <api/typedefs.h>

#include <algorithm>
#include <api/AuthContext.hpp>
#include <random>

bool AuthContext::isInList(DatabaseBase::ListType type,
                           const UserId user) const {
    switch (_impl->checkUserInList(type, user)) {
        case DatabaseBase::ListResult::OK:
            return true;
        case DatabaseBase::ListResult::BACKEND_ERROR:
            LOG(ERROR) << "Backend error in checkUserInList()";
            // Fail closed: on a backend error treat the user as being in the
            // blacklist (deny) and not in the whitelist (deny). Both access
            // levels then deny rather than silently granting access when the
            // database is unavailable.
            return type == DatabaseBase::ListType::BLACKLIST;
        case DatabaseBase::ListResult::ALREADY_IN_OTHER_LIST:
        case DatabaseBase::ListResult::NOT_IN_LIST:
            return false;
        default:
            LOG(ERROR) << "Unknown error in checkUserInList()";
            return false;
    }
}

AuthContext::Result AuthContext::isAuthorized(
    const Message::Ptr& message, const AccessLevel flags,
    const MessageAgePolicy agePolicy) const {
    if (!message) {
        return {false, Result::Reason::Unknown};
    }
    if (agePolicy == MessageAgePolicy::RequireFresh &&
        !isUnderTimeLimit(message)) {
        return {false, Result::Reason::MessageTooOld};
    }
    if (!message->from || !*message->from) {
        // If the message has no sender, we can't authorize it. Internal
        // dispatches deliberately retain the authenticated Telegram sender.
        return {false, Result::Reason::Unknown};
    }
    return isAuthorized(*message->from, flags);
}

// The group user id is a special case, as it is not a bot but should be treated
// as one for ACL purposes Telegram-static-defined user id for "Group", or admin
// annoymous user.
constexpr UserId kGroupUserId = 1087968824;
// The Telegram official account is also a special case, as it is not a bot but
// should be treated as one for ACL purposes.
constexpr UserId kTelegramOfficialAccountId = 777000;

constexpr std::array<UserId, 2> kSpecialBotUserIds = {
    kGroupUserId, kTelegramOfficialAccountId};

AuthContext::Result AuthContext::isAuthorized(const User::Ptr& user,
                                              const AccessLevel flags) const {
    std::optional<UserId> id;

    // Negative user id always means channel or group, which should be treated
    // as bot for ACL purposes
    if (user && (std::ranges::find(kSpecialBotUserIds, user->id) !=
                     kSpecialBotUserIds.end() ||
                 user->id < 0)) {
        // Special case for group user and Telegram official account, treat as
        // bot
        return {false, Result::Reason::UserIsBot};
    }

    if (user && !user->isBot) {
        // Obtain id
        id = user->id;
    }
    // If user is bot, quickly send off
    // if acl
    if (!id) {
        if (flags > AccessLevel::Unprotected) {
            return {false, Result::Reason::UserIsBot};
        } else {
            return {true, Result::Reason::Ok};
        }
    }

    bool isInBlacklist = isInList(DatabaseBase::ListType::BLACKLIST, *id);
    bool isInWhitelist = isInList(DatabaseBase::ListType::WHITELIST, *id);
    bool isOwner = *id == _impl->getOwnerUserId();
    switch (flags) {
        case AccessLevel::User: {
            return {isOwner || !isInBlacklist, Result::Reason::ForbiddenUser};
        }
        case AccessLevel::AdminUser: {
            return {isOwner || (!isInBlacklist && isInWhitelist),
                    isInBlacklist ? Result::Reason::ForbiddenUser
                                  : Result::Reason::PermissionDenied};
        }
        case AccessLevel::Owner: {
            return {isOwner, Result::Reason::PermissionDenied};
        }
        case AccessLevel::Unprotected: {
            return {!!id, Result::Reason::UserIsBot};
        }
        default:
            LOG(ERROR) << "Should not reach";
            return {false, Result::Reason::Unknown};
    }
}

bool AuthContext::isUnderTimeLimit(const Message::Ptr& msg) noexcept {
    return isUnderTimeLimit(msg->date);
}

bool AuthContext::isUnderTimeLimit(const time_t time) noexcept {
    const auto MessageTp = std::chrono::system_clock::from_time_t(time);
    const auto CurrentTp = std::chrono::system_clock::now();
    return (CurrentTp - MessageTp) <= kMaxTimestampDelay;
}

std::string AuthContext::createOwnerSetupCode() {
    // No characters that are easily mistaken for each other. 10 of these are
    // about 49 bits, far beyond what can be guessed through Telegram.
    constexpr std::string_view kAlphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789";
    constexpr std::size_t kLength = 10;

    std::random_device source;
    std::uniform_int_distribution<std::size_t> index(0, kAlphabet.size() - 1);
    _ownerSetupCode.clear();
    for (std::size_t i = 0; i < kLength; ++i) {
        _ownerSetupCode += kAlphabet[index(source)];
    }
    return _ownerSetupCode;
}

bool AuthContext::isOwnerSetupCode(const std::string_view input) const {
    return !_ownerSetupCode.empty() &&
           absl::EqualsIgnoreCase(input, _ownerSetupCode);
}
