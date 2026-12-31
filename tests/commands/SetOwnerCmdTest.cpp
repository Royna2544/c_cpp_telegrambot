#include <absl/strings/ascii.h>

#include <string>

#include "CommandModulesTest.hpp"

using testing::StrEq;

class SetOwnerCommandTest : public CommandTestBase {
   public:
    SetOwnerCommandTest() : CommandTestBase("setowner") {}
    ~SetOwnerCommandTest() override = default;

   protected:
    void SetUp() override {
        CommandTestBase::SetUp();
        code = provideInject.get<Providers*>()->auth->createOwnerSetupCode();
        ON_CALL(*database, getOwnerUserId())
            .WillByDefault(Return(std::nullopt));
    }

    void expectRejected() {
        EXPECT_CALL(*database, claimOwnerUserId(_)).Times(0);
        EXPECT_CALL(strings, get(Strings::OWNER_SETUP_CODE_NEEDED))
            .WillOnce(Return("code needed"));
        willSendReplyMessage(StrEq("code needed"));
        execute();
    }

    void expectClaimed() {
        EXPECT_CALL(*database, claimOwnerUserId(TEST_USER_ID))
            .WillOnce(Return(DatabaseBase::OwnerClaimResult::OK));
        EXPECT_CALL(strings, get(Strings::BOT_OWNER_SET))
            .WillOnce(Return("owner set"));
        willSendReplyMessage(StrEq("owner set"));
        execute();
    }

    std::string code;
};

TEST_F(SetOwnerCommandTest, RejectsMissingCode) {
    setCommandExtArgs();
    expectRejected();
}

TEST_F(SetOwnerCommandTest, RejectsWrongCode) {
    setCommandExtArgs({" ", code + "X"});
    expectRejected();
}

TEST_F(SetOwnerCommandTest, ClaimsWithCode) {
    setCommandExtArgs({" ", code});
    expectClaimed();
}

TEST_F(SetOwnerCommandTest, IgnoresCaseOfCode) {
    setCommandExtArgs({" ", absl::AsciiStrToLower(code)});
    expectClaimed();
}

TEST_F(SetOwnerCommandTest, StaysSilentOnceOwnerIsSet) {
    ON_CALL(*database, getOwnerUserId()).WillByDefault(Return(TEST_USER_ID));
    EXPECT_CALL(*database, claimOwnerUserId(_)).Times(0);
    EXPECT_CALL(*botApi, sendMessage_impl(_, _, _, _, _)).Times(0);
    setCommandExtArgs({" ", code});
    execute();
}
