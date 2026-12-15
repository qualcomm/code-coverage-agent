// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

/* Synthetic fixture: invented socket-style API for Intake E2E tests. */
#ifndef NET_SOCKET_H
#define NET_SOCKET_H

#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

int Net_open(const char *host, int port);
int Net_close(int handle);
int Net_send(int handle, const void *data, size_t length);

static inline int Net_isValid(int handle) { return handle >= 0; }

#ifdef __cplusplus
}
#endif

#endif /* NET_SOCKET_H */
