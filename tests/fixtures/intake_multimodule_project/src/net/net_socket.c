// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

/* Synthetic fixture implementation. */
#include "net_socket.h"

int Net_open(const char *host, int port)
{
    return (host != NULL && port > 0) ? 3 : -1;
}

int Net_close(int handle)
{
    return Net_isValid(handle) ? 0 : -1;
}

int Net_send(int handle, const void *data, size_t length)
{
    if (!Net_isValid(handle) || data == NULL) {
        return -1;
    }
    return (int)length;
}
