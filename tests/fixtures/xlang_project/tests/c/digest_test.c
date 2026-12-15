// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

int xl_rs_digest(int value);

int main(void)
{
    return xl_rs_digest(3) == 0;
}
