// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#ifndef XL_PUBLIC_API_H
#define XL_PUBLIC_API_H

int Xl_open(int flags);
int Xl_close(int handle);
int Xl_digest_finish(int value);
int Xl_reset(void);
int Xl_status(void);
int Xl_flush(void);

#endif
