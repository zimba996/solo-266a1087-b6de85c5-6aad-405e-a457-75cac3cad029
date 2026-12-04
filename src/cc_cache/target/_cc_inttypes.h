/*
 * Freestanding fixed-width integer shim.
 *
 * The build uses -ffreestanding, so <stdint.h> / <stddef.h> are not
 * guaranteed to be available. Submitted headers are restricted to integer
 * macros and may use the usual fixed-width cast spellings; provide them
 * here as compiler built-in typedefs instead.
 */
#pragma once

typedef __INT8_TYPE__        int8_t;
typedef __INT16_TYPE__       int16_t;
typedef __INT32_TYPE__       int32_t;
typedef __INT64_TYPE__       int64_t;
typedef __UINT8_TYPE__       uint8_t;
typedef __UINT16_TYPE__      uint16_t;
typedef __UINT32_TYPE__      uint32_t;
typedef __UINT64_TYPE__      uint64_t;
typedef __INTPTR_TYPE__      intptr_t;
typedef __UINTPTR_TYPE__     uintptr_t;
typedef __SIZE_TYPE__        size_t;
typedef __PTRDIFF_TYPE__     ssize_t;
