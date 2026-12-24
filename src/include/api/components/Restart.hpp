#pragma once

#include "api/TgBotApiImpl.hpp"

class TgBotApiImpl::RestartCommand {
    TgBotApiImpl::Ptr _api;
    // The /restart that is waiting for the poll loop, if any.
    Message::Ptr _request;

    void commandFunction(MessageExt::Ptr message);
    [[noreturn]] void restart(const Message::Ptr& request);

   public:
    explicit RestartCommand(TgBotApiImpl::Ptr api);

    // Replaces the process if /restart was received. Restarting unloads the
    // command modules, which deadlocks inside a command listener: the event
    // broadcaster holds its lock while one runs. Call this between updates.
    void restartIfRequested();
};
