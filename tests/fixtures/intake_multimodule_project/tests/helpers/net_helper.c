// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include "net_helper.h"
#include "../../src/net/net_socket.h"

int NetHelper_connect(const char *host)
{
    return Net_open(host, 8080);
}
