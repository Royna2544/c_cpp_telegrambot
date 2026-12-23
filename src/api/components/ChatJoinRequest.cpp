#include "tgbot/types/ChatJoinRequest.h"
#include "tgbot/types/ChatMemberAdministrator.h"
#include "tgbot/types/ChatMemberOwner.h"

#include <absl/strings/str_replace.h>
#include <absl/strings/strip.h>
#include <trivial_helpers/_tgbot.h>

#include <algorithm>
#include <api/components/ChatJoinRequest.hpp>
#include <mutex>
#include <string>

#include "api/TgBotApi.hpp"

namespace {

// Identifies a request in callback data. The date alone does not: two requests
// can arrive within the same second.
std::string requestKey(const TgBot::ChatJoinRequest::Ptr& request) {
    return fmt::format("{}_{}_", request->chat->id, request->from->id);
}

std::string escapeHtml(const std::string_view text) {
    return absl::StrReplaceAll(text,
                               {{"&", "&amp;"}, {"<", "&lt;"}, {">", "&gt;"}});
}

}  // namespace

void TgBotApiImpl::ChatJoinRequestImpl::onChatJoinRequestFunction(
    TgBot::ChatJoinRequest::Ptr ptr) {
    if (!AuthContext::isUnderTimeLimit(ptr->date)) {
        // No need to add old requests.
        return;
    }
    const auto key = requestKey(ptr);
    templateMarkup->inlineKeyboard.at(0).at(0)->callbackData =
        fmt::format("chatjoin_{}approve", key);
    templateMarkup->inlineKeyboard.at(0).at(1)->callbackData =
        fmt::format("chatjoin_{}disapprove", key);
    templateMarkup->inlineKeyboard.at(1).at(0)->callbackData =
        fmt::format("chatjoin_{}ban", key);

    auto msg = _api->sendMessage<TgBotApi::ParseMode::HTML>(
        ptr->chat,
        fmt::format(
            "A new chat join request by <a href=\"tg://user?id={}\">{}</a>",
            ptr->from->id, escapeHtml(ptr->from->firstName)),
        templateMarkup);
    const std::lock_guard<std::mutex> _(mutex);
    joinReqs.emplace_back(std::move(msg), std::move(ptr));
}

void TgBotApiImpl::ChatJoinRequestImpl::onCallbackQueryFunction(
    const TgBot::CallbackQuery::Ptr& query) {
    absl::string_view queryData = query->data;
    if (!absl::ConsumePrefix(&queryData, "chatjoin_")) {
        return;
    }
    const std::lock_guard<std::mutex> _(mutex);
    auto reqIt = std::ranges::find_if(joinReqs, [queryData](const auto& req) {
        return absl::StartsWith(queryData, requestKey(req.second));
    });
    if (reqIt != joinReqs.end()) {
        // Only chat administrators / the creator may action a join request.
        // Fail closed: if the membership lookup fails (null), deny rather than
        // fall through to approving/banning.
        auto user = _api->getApi().getChatMember(reqIt->first->chat->id,
                                                 query->from->id);
        if (!user ||
            (user->status != TgBot::ChatMemberAdministrator::STATUS &&
             user->status != TgBot::ChatMemberOwner::STATUS)) {
            _api->answerCallbackQuery(query->id,
                                      "Sorry, you are not allowed to");
            return;
        }
        LOG(INFO) << fmt::format("Accepting internal {} by user {}",
                                 query->data, query->from);
        const auto& request = reqIt->second;
        if (!absl::ConsumePrefix(&queryData, requestKey(request))) {
            LOG(ERROR) << "Cannot consume request prefix: " << query->data
                       << ". Parsed item: " << queryData;
            return;
        }
        std::string result;
        if (queryData == "approve") {
            LOG(INFO) << fmt::format("Approving {} in chat {}", request->from,
                                     request->chat);
            _api->getApi().approveChatJoinRequest(request->chat->id,
                                                  request->from->id);
            _api->getApi().answerCallbackQuery(query->id, "Approved user");
            result = fmt::format("Approved user {} by {}", request->from,
                                 query->from);
        } else if (queryData == "disapprove") {
            LOG(INFO) << fmt::format("Declining {} in chat {}", request->from,
                                     request->chat);
            _api->getApi().declineChatJoinRequest(request->chat->id,
                                                  request->from->id);
            _api->getApi().answerCallbackQuery(query->id, "Declined user");

            result = fmt::format("Declined user {} by {}", request->from,
                                 query->from);
        } else if (queryData == "ban") {
            LOG(INFO) << fmt::format("Declining and Banning {} in chat {}",
                                     request->from, request->chat);
            // declineChatJoinRequest is not implied by banChatMember somehow...
            _api->getApi().declineChatJoinRequest(request->chat->id,
                                                  request->from->id);
            _api->getApi().banChatMember(request->chat->id, request->from->id);
            _api->getApi().answerCallbackQuery(query->id, "Banned user");
            result = fmt::format("Declined and banned user {} by {}",
                                 request->from, query->from);
        } else {
            LOG(ERROR) << "Invalid payload: " << query->data
                       << ". Parsed item: " << queryData;
            _api->getApi().answerCallbackQuery(query->id,
                                               "Error occurred while parsing");
            return;
        }
        _api->editMessage(reqIt->first, result);
        // Erase the request from the list after handling it.
        joinReqs.erase(reqIt);
    }
}

void TgBotApiImpl::ChatJoinRequestImpl::onChatMemberFunction(
    const TgBot::ChatMemberUpdated::Ptr& update) {
    const std::lock_guard<std::mutex> _(mutex);
    const auto pred = [update](const auto& request) {
        return request.second->chat->id == update->chat->id &&
               request.second->from->id == update->newChatMember->user->id &&
               update->newChatMember->status == TgBot::ChatMemberMember::STATUS;
    };
    std::ranges::for_each(joinReqs, [pred, this, update](const auto& request) {
        if (pred(request)) {
            LOG(INFO) << fmt::format(
                "Handling externally accepted user {} by {}",
                update->newChatMember->user, update->from);
            _api->deleteMessage(request.first);
        }
    });
    // Erase if the user is now a part of the chat.
    const auto [b, e] = std::ranges::remove_if(joinReqs, pred);
    joinReqs.erase(b, e);
}

TgBotApiImpl::ChatJoinRequestImpl::ChatJoinRequestImpl(TgBotApiImpl::Ptr api)
    : _api(api) {
    // Create keyboard with common markup content
    templateMarkup = std::make_shared<TgBot::InlineKeyboardMarkup>();
    templateMarkup->inlineKeyboard.resize(2);
    templateMarkup->inlineKeyboard.at(0).resize(2);
    templateMarkup->inlineKeyboard.at(0).at(0) =
        std::make_shared<TgBot::InlineKeyboardButton>();
    templateMarkup->inlineKeyboard.at(0).at(0)->text = "✅ Approve user";
    templateMarkup->inlineKeyboard.at(0).at(1) =
        std::make_shared<TgBot::InlineKeyboardButton>();
    templateMarkup->inlineKeyboard.at(0).at(1)->text = "❌ Decline user";
    templateMarkup->inlineKeyboard.at(1).resize(1);
    templateMarkup->inlineKeyboard.at(1).at(0) =
        std::make_shared<TgBot::InlineKeyboardButton>();
    templateMarkup->inlineKeyboard.at(1).at(0)->text = "❗️ Ban user";

    _api->getEvents().onChatJoinRequest(
        [this](TgBot::ChatJoinRequest::Ptr query) {
            try {
                onChatJoinRequestFunction(std::move(query));
            } catch (const TgBot::TgException& ex) {
                LOG(ERROR) << "Error in onChatJoinRequest: " << ex.what();
            }
        });
    _api->onCallbackQuery("[builtin::ChatJoinRequest]",
                          [this](const TgBot::CallbackQuery::Ptr& query) {
                              onCallbackQueryFunction(query);
                          });
    _api->getEvents().onChatMember(
        [this](const TgBot::ChatMemberUpdated::Ptr& update) {
            try {
                onChatMemberFunction(update);
            } catch (const TgBot::TgException& ex) {
                LOG(ERROR) << "Error in onChatMember: " << ex.what();
            }
        });
}