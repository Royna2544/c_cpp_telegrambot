#pragma once

#include <api/typedefs.h>
#include <tgbot/types/Message.h>

#include <chrono>
#include <database/DatabaseBase.hpp>
#include <string>
#include <string_view>

#include "trivial_helpers/fruit_inject.hpp"

using TgBot::Message;
using TgBot::User;

class AuthContext {
   public:
    APPLE_EXPLICIT_INJECT(AuthContext(DatabaseBase* database))
        : _impl(database) {}

    // AccessLevel
    // Unprotected: Anything including bot messages
    // User: Requires a valid user (Human) excl. blacklist
    // AdminUser: Owner or whitelisted user
    // Owner: The configured bot owner only
    enum class AccessLevel {
        Unprotected,
        User,
        AdminUser,
        Owner,
    };

    // Telegram updates must be fresh when first admitted. Work derived from an
    // update may finish later (for example, after an LLM response), so an
    // internal dispatch can re-check the sender's current ACL without treating
    // the original update timestamp as a second admission deadline.
    enum class MessageAgePolicy {
        RequireFresh,
        AuthenticatedInternal,
    };

    // Holds result of isAuthorized() function
    struct Result {
        // Reason for authorization failure.
        enum class Reason {
            /// Default value. Should not occur unless explicitly set
            Unknown,
            /// Authorization succeeded.
            Ok,
            /// Message timestamp is too far in the past (expired).
            MessageTooOld,
            /// Sender is in the blacklist.
            ForbiddenUser,
            /// Sender lacks permission to run a privileged command.
            PermissionDenied,
            /// Sender is a bot, and bots are not allowed.
            UserIsBot
        };
        std::pair<bool, Reason> result;

        operator bool() const { return result.first; }

        // Constructor for Result.
        Result(const bool cond_, const Reason reason_) {
            if (cond_) {
                result = {true, Reason::Ok};
            } else {
                result = {false, reason_};
            }
        }
    };

    /**
     * @brief Checks if the message is authorized to be processed by the bot.
     *
     * This function checks if the message is from a user, and if the user is
     * authorized to use the bot. The authorization is determined by the
     * blacklists and whitelists in the database.
     *
     * @param user The Telegram user.
     * @param flags A bitwise combination of the AuthContext::AccessLevel
     * values.
     * @return True if the message is authorized, false otherwise.
     */

    [[nodiscard]] Result isAuthorized(
        const User::Ptr& user,
        const AccessLevel flags = AccessLevel::Unprotected) const;

    // Overload taking a message instead of user
    [[nodiscard]] Result isAuthorized(
        const Message::Ptr& message,
        const AccessLevel flags = AccessLevel::Unprotected,
        MessageAgePolicy agePolicy = MessageAgePolicy::RequireFresh) const;

    /**
     * @brief Checks if the message is within the allowed time limit.
     *
     * This function checks if the time difference between the current time and
     * the time of the received message is less than or equal to the maximum
     * allowed timestamp delay. If the time difference exceeds the maximum
     * allowed timestamp delay, the function returns false, indicating that the
     * message is not within the allowed time limit.
     *
     * @param message The Telegram message.
     * @return True if the message is within the allowed time limit, false
     * otherwise.
     */
    static bool isUnderTimeLimit(const Message::Ptr& msg) noexcept;
    // Overload taking a time_t
    static bool isUnderTimeLimit(const time_t time) noexcept;

    [[nodiscard]] bool isInList(DatabaseBase::ListType type,
                                const UserId user) const;

    /**
     * @brief Creates the code that /setowner requires.
     *
     * A bot without an owner belongs to whoever claims it first. The code is
     * only written to the log, so knowing it proves access to the machine the
     * bot runs on. Call this before updates are handled.
     *
     * @return The new code. It is valid until the bot exits.
     */
    [[nodiscard]] std::string createOwnerSetupCode();

    // Whether the input is that code, ignoring case. Always false if no code
    // was created.
    [[nodiscard]] bool isOwnerSetupCode(std::string_view input) const;

   private:
    DatabaseBase* _impl;
    std::string _ownerSetupCode;
};

constexpr std::chrono::seconds kMaxTimestampDelay = std::chrono::seconds(10);
constexpr std::chrono::seconds kErrorRecoveryDelay = std::chrono::seconds(7);
constexpr std::chrono::seconds kErrorMaxDuration = std::chrono::minutes(5);
static_assert(kMaxTimestampDelay > kErrorRecoveryDelay);

inline std::ostream& operator<<(std::ostream& self,
                                const AuthContext::Result::Reason& reason) {
#define CASE_STR(enum)                      \
    case AuthContext::Result::Reason::enum: \
        self << #enum;                      \
        break

    switch (reason) {
        CASE_STR(Unknown);
        CASE_STR(Ok);
        CASE_STR(MessageTooOld);
        CASE_STR(ForbiddenUser);
        CASE_STR(PermissionDenied);
        CASE_STR(UserIsBot);
    };

#undef CASE_STR
    return self;
}

inline std::ostream& operator<<(std::ostream& self,
                                const AuthContext::AccessLevel& level) {
#define CASE_STR(enum)                   \
    case AuthContext::AccessLevel::enum: \
        self << #enum;                   \
        break

    switch (level) {
        CASE_STR(Unprotected);
        CASE_STR(User);
        CASE_STR(AdminUser);
        CASE_STR(Owner);
    };

#undef CASE_STR
    return self;
}
constexpr inline auto operator<=>(const AuthContext::AccessLevel lhs,
                                  const AuthContext::AccessLevel rhs) {
    return static_cast<int>(lhs) <=> static_cast<int>(rhs);
}
