#include <absl/strings/ascii.h>
#include <api/typedefs.h>
#include <fruit/fruit.h>
#include <gmock/gmock.h>
#include <gtest/gtest.h>

#include <api/AuthContext.hpp>
#include <chrono>
#include <database/bot/TgBotDatabaseImpl.hpp>
#include <memory>

#include "mocks/DatabaseBase.hpp"

using testing::_;
using testing::Return;

struct AuthParam {
    UserId userId{};
    AuthContext::AccessLevel level{};
    struct {
        bool ret = false;
        AuthContext::Result::Reason reason{};
    } expected;
};

constexpr static UserId FAKE_OWNER_ID = 120412;
constexpr static UserId FAKE_BLACKLISTED_ID = 123456;
constexpr static UserId FAKE_WHITELISTED_ID = 1234567890;
constexpr static UserId FAKE_RANDOM_ID = 1234567891;
constexpr static UserId FAKE_BACKEND_ERROR_ID = 999999;
constexpr static UserId FAKE_BLACKLISTED_OWNER_ID = 888888;

std::ostream& operator<<(std::ostream& os, const AuthParam& Authparam) {
    switch (Authparam.userId) {
        case FAKE_OWNER_ID:
            os << "Owner";
            break;
        case FAKE_BLACKLISTED_ID:
            os << "BlacklistedUser";
            break;
        case FAKE_WHITELISTED_ID:
            os << "WhitelistedUser";
            break;
        case FAKE_RANDOM_ID:
            os << "RandomUser";
            break;
        case FAKE_BACKEND_ERROR_ID:
            os << "BackendErrorUser";
            break;
        default:
            os << "User(" << Authparam.userId << ")";
            break;
    }
    os << " With level: " << Authparam.level;
    os << ", Expected: ret=" << Authparam.expected.ret;
    os << ", reason=" << Authparam.expected.reason;
    return os;
}

fruit::Component<AuthContext, MockDatabase> getAuthComponent() {
    return fruit::createComponent().bind<DatabaseBase, MockDatabase>();
}

class AuthContextTest : public ::testing::TestWithParam<AuthParam> {
   protected:
    void SetUp() override {}

   public:
    static void MakeMessageDateBefore(Message::Ptr& message) {
        using std::chrono_literals::operator""s;

        const auto before =
            std::chrono::system_clock::now() - kMaxTimestampDelay - 1s;
        message->date = std::chrono::system_clock::to_time_t(before);
    }

    // The new MockDatabase would be deleted by databaseImpl
    AuthContextTest()
        : injector(getAuthComponent),
          database(injector.get<MockDatabase*>()),
          auth(injector.get<AuthContext*>()) {}

    fruit::Injector<AuthContext, MockDatabase> injector;
    MockDatabase* database;
    AuthContext* auth;
};

TEST_F(AuthContextTest,
       DelayedAuthenticatedInternalDispatchSkipsOnlyMessageAge) {
    auto message = std::make_shared<Message>();
    message->from = std::make_shared<TgBot::User>();
    (*message->from)->id = FAKE_OWNER_ID;
    MakeMessageDateBefore(message);

    ON_CALL(*database, getOwnerUserId).WillByDefault(Return(FAKE_OWNER_ID));
    ON_CALL(*database,
            checkUserInList(DatabaseBase::ListType::BLACKLIST, FAKE_OWNER_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::NOT_IN_LIST));
    ON_CALL(*database,
            checkUserInList(DatabaseBase::ListType::WHITELIST, FAKE_OWNER_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::NOT_IN_LIST));

    const auto inbound =
        auth->isAuthorized(message, AuthContext::AccessLevel::Owner);
    EXPECT_FALSE(inbound);
    EXPECT_EQ(inbound.result.second,
              AuthContext::Result::Reason::MessageTooOld);

    const auto internal = auth->isAuthorized(
        message, AuthContext::AccessLevel::Owner,
        AuthContext::MessageAgePolicy::AuthenticatedInternal);
    EXPECT_TRUE(internal);
    EXPECT_EQ(internal.result.second, AuthContext::Result::Reason::Ok);
}

TEST_F(AuthContextTest, DelayedInternalDispatchStillEnforcesTargetAccess) {
    ON_CALL(*database, getOwnerUserId).WillByDefault(Return(FAKE_OWNER_ID));
    ON_CALL(*database, checkUserInList(DatabaseBase::ListType::BLACKLIST,
                                       FAKE_WHITELISTED_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::NOT_IN_LIST));
    ON_CALL(*database, checkUserInList(DatabaseBase::ListType::WHITELIST,
                                       FAKE_WHITELISTED_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::OK));
    ON_CALL(*database, checkUserInList(DatabaseBase::ListType::BLACKLIST,
                                       FAKE_BLACKLISTED_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::OK));
    ON_CALL(*database, checkUserInList(DatabaseBase::ListType::WHITELIST,
                                       FAKE_BLACKLISTED_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::NOT_IN_LIST));

    auto nonOwner = std::make_shared<Message>();
    nonOwner->from = std::make_shared<TgBot::User>();
    (*nonOwner->from)->id = FAKE_WHITELISTED_ID;
    MakeMessageDateBefore(nonOwner);
    const auto ownerOnly = auth->isAuthorized(
        nonOwner, AuthContext::AccessLevel::Owner,
        AuthContext::MessageAgePolicy::AuthenticatedInternal);
    EXPECT_FALSE(ownerOnly);
    EXPECT_EQ(ownerOnly.result.second,
              AuthContext::Result::Reason::PermissionDenied);

    auto blacklisted = std::make_shared<Message>();
    blacklisted->from = std::make_shared<TgBot::User>();
    (*blacklisted->from)->id = FAKE_BLACKLISTED_ID;
    MakeMessageDateBefore(blacklisted);
    const auto userCommand = auth->isAuthorized(
        blacklisted, AuthContext::AccessLevel::User,
        AuthContext::MessageAgePolicy::AuthenticatedInternal);
    EXPECT_FALSE(userCommand);
    EXPECT_EQ(userCommand.result.second,
              AuthContext::Result::Reason::ForbiddenUser);
}

TEST_P(AuthContextTest, expectedForMessagesInTime) {
    const auto& Authparam = GetParam();
    auto message = std::make_shared<Message>();
    message->from = std::make_shared<TgBot::User>();
    (*message->from)->id = Authparam.userId;

    // Set up some expectations

    // Returning owner
    ON_CALL(*database, getOwnerUserId).WillByDefault(Return(FAKE_OWNER_ID));
    ON_CALL(*database,
            checkUserInList(DatabaseBase::ListType::WHITELIST, FAKE_OWNER_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::ALREADY_IN_OTHER_LIST));
    ON_CALL(*database,
            checkUserInList(DatabaseBase::ListType::BLACKLIST, FAKE_OWNER_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::ALREADY_IN_OTHER_LIST));

    // Returning blacklisted
    ON_CALL(*database, checkUserInList(DatabaseBase::ListType::BLACKLIST,
                                       FAKE_BLACKLISTED_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::OK));
    ON_CALL(*database, checkUserInList(DatabaseBase::ListType::WHITELIST,
                                       FAKE_BLACKLISTED_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::ALREADY_IN_OTHER_LIST));

    // Returning whitelisted
    ON_CALL(*database, checkUserInList(DatabaseBase::ListType::WHITELIST,
                                       FAKE_WHITELISTED_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::OK));
    ON_CALL(*database, checkUserInList(DatabaseBase::ListType::BLACKLIST,
                                       FAKE_WHITELISTED_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::ALREADY_IN_OTHER_LIST));

    // Returning neither
    ON_CALL(*database,
            checkUserInList(DatabaseBase::ListType::WHITELIST, FAKE_RANDOM_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::NOT_IN_LIST));
    ON_CALL(*database,
            checkUserInList(DatabaseBase::ListType::BLACKLIST, FAKE_RANDOM_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::NOT_IN_LIST));

    // Database backend error: list checks must fail closed (treat as
    // blacklisted / not whitelisted), so all access levels are denied.
    ON_CALL(*database, checkUserInList(DatabaseBase::ListType::WHITELIST,
                                       FAKE_BACKEND_ERROR_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::BACKEND_ERROR));
    ON_CALL(*database, checkUserInList(DatabaseBase::ListType::BLACKLIST,
                                       FAKE_BACKEND_ERROR_ID))
        .WillByDefault(Return(DatabaseBase::ListResult::BACKEND_ERROR));

    // Unloading of database
    ON_CALL(*database, unload).WillByDefault(Return(true));

    // Modify date to current date
    message->date =
        std::chrono::system_clock::to_time_t(std::chrono::system_clock::now());

    const auto res = auth->isAuthorized(message, Authparam.level);
    if (Authparam.expected.ret) {
        EXPECT_TRUE(res);
        EXPECT_EQ(res.result.second, AuthContext::Result::Reason::Ok);
    } else {
        EXPECT_FALSE(res);
        EXPECT_EQ(res.result.second, Authparam.expected.reason);
    }
}

TEST_F(AuthContextTest, OwnerSetupCodeOnlyMatchesOnceCreated) {
    EXPECT_FALSE(auth->isOwnerSetupCode(""));

    const auto code = auth->createOwnerSetupCode();
    EXPECT_EQ(code.size(), 10U);
    EXPECT_TRUE(auth->isOwnerSetupCode(code));
    EXPECT_FALSE(auth->isOwnerSetupCode(""));
    EXPECT_FALSE(auth->isOwnerSetupCode(code.substr(1)));

    const auto next = auth->createOwnerSetupCode();
    EXPECT_NE(next, code);
    EXPECT_FALSE(auth->isOwnerSetupCode(code));
}

TEST_F(AuthContextTest, ConfiguredOwnerCannotBeLockedOutByBlacklistEntry) {
    auto user = std::make_shared<TgBot::User>();
    user->id = FAKE_BLACKLISTED_OWNER_ID;

    EXPECT_CALL(*database, getOwnerUserId)
        .WillOnce(Return(FAKE_BLACKLISTED_OWNER_ID));
    EXPECT_CALL(*database, checkUserInList(DatabaseBase::ListType::BLACKLIST,
                                           FAKE_BLACKLISTED_OWNER_ID))
        .WillOnce(Return(DatabaseBase::ListResult::OK));
    EXPECT_CALL(*database, checkUserInList(DatabaseBase::ListType::WHITELIST,
                                           FAKE_BLACKLISTED_OWNER_ID))
        .WillOnce(Return(DatabaseBase::ListResult::ALREADY_IN_OTHER_LIST));

    const auto result =
        auth->isAuthorized(user, AuthContext::AccessLevel::AdminUser);

    EXPECT_TRUE(result);
    EXPECT_EQ(result.result.second, AuthContext::Result::Reason::Ok);
}

INSTANTIATE_TEST_SUITE_P(
    AuthContextTest, AuthContextTest,
    ::testing::Values(
        // Owner access #AdminUser
        AuthParam{FAKE_OWNER_ID,
                  AuthContext::AccessLevel::AdminUser,
                  {true, AuthContext::Result::Reason::Ok}},

        // Only the configured owner receives #Owner access.
        AuthParam{FAKE_OWNER_ID,
                  AuthContext::AccessLevel::Owner,
                  {true, AuthContext::Result::Reason::Ok}},
        AuthParam{FAKE_WHITELISTED_ID,
                  AuthContext::AccessLevel::Owner,
                  {false, AuthContext::Result::Reason::PermissionDenied}},

        // RandomUser access #User
        AuthParam{FAKE_RANDOM_ID,
                  AuthContext::AccessLevel::User,
                  {true, AuthContext::Result::Reason::Ok}},

        // Owner access #Unprotected
        AuthParam{FAKE_OWNER_ID,
                  AuthContext::AccessLevel::Unprotected,
                  {true, AuthContext::Result::Reason::Ok}},

        // RandomUser access #Unprotected
        AuthParam{FAKE_RANDOM_ID,
                  AuthContext::AccessLevel::Unprotected,
                  {true, AuthContext::Result::Reason::Ok}},

        // Owner access #AdminUser
        AuthParam{FAKE_OWNER_ID,
                  AuthContext::AccessLevel::AdminUser,
                  {true, AuthContext::Result::Reason::Ok}},

        // RandomUser access #AdminUser
        AuthParam{FAKE_RANDOM_ID,
                  AuthContext::AccessLevel::AdminUser,
                  {false, AuthContext::Result::Reason::PermissionDenied}},

        // Blacklist access #User
        AuthParam{FAKE_BLACKLISTED_ID,
                  AuthContext::AccessLevel::User,
                  {false, AuthContext::Result::Reason::ForbiddenUser}},

        // Whitelist access #AdminUser
        AuthParam{FAKE_WHITELISTED_ID,
                  AuthContext::AccessLevel::AdminUser,
                  {true, AuthContext::Result::Reason::Ok}},

        // Blacklist access #AdminUser
        AuthParam{FAKE_BLACKLISTED_ID,
                  AuthContext::AccessLevel::AdminUser,
                  {false, AuthContext::Result::Reason::ForbiddenUser}},

        // WhiteList access #User
        AuthParam{FAKE_WHITELISTED_ID,
                  AuthContext::AccessLevel::User,
                  {true, AuthContext::Result::Reason::Ok}},

        // Backend error fails closed at #User (blacklist treated as in-list)
        AuthParam{FAKE_BACKEND_ERROR_ID,
                  AuthContext::AccessLevel::User,
                  {false, AuthContext::Result::Reason::ForbiddenUser}},

        // Backend error fails closed at #AdminUser
        AuthParam{FAKE_BACKEND_ERROR_ID,
                  AuthContext::AccessLevel::AdminUser,
                  {false, AuthContext::Result::Reason::ForbiddenUser}}));
