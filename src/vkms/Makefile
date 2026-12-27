# SPDX-License-Identifier: GPL-2.0+

KDIR ?= /lib/modules/$(shell uname -r)/build

# External-module builds do not inherit the toolchain used to build the
# kernel. Select Kbuild's LLVM toolchain when the target kernel was built with
# Clang + LLD (otherwise Kbuild may combine Clang's `-mlinker` setting with GNU
# ld), or CC=clang when built with Clang + GNU binutils.
KBUILD_IS_CLANG := $(shell if grep -h -q '^CONFIG_CC_IS_CLANG=y' \
	'$(KDIR)/.config' '$(KDIR)/include/config/auto.conf' 2>/dev/null; then printf '1'; fi)
KBUILD_IS_LLD := $(shell if grep -h -q '^CONFIG_LD_IS_LLD=y' \
	'$(KDIR)/.config' '$(KDIR)/include/config/auto.conf' 2>/dev/null; then printf '1'; fi)

ifeq ($(KBUILD_IS_CLANG),1)
ifeq ($(KBUILD_IS_LLD),1)
KBUILD_TOOLCHAIN := LLVM=1
PROBE_TOOLCHAIN := --llvm
VKMS_NM := llvm-nm
else
KBUILD_TOOLCHAIN := CC=clang
PROBE_TOOLCHAIN := --cc clang
VKMS_NM := nm
endif
else
KBUILD_TOOLCHAIN :=
PROBE_TOOLCHAIN :=
VKMS_NM := nm
endif

FEATURE_HEADER := $(CURDIR)/vkms_oot_features.h
ATOMIC_API_PROBE := $(CURDIR)/../../scripts/probe-drm-atomic-api.sh

ifneq ($(src),)
# Keep the module metadata in sync with the release used by DKMS.
monitorize_vkms_version := $(strip $(shell cat "$(src)/../../VERSION"))
ifeq ($(monitorize_vkms_version),)
$(error Missing Monitorize VKMS release version)
endif
CFLAGS_vkms_drv.o += -DMONITORIZE_VKMS_VERSION='"$(monitorize_vkms_version)"'
endif

obj-m := monitorize_vkms.o

monitorize_vkms-y := \
	vkms_drv.o \
	vkms_plane.o \
	vkms_output.o \
	vkms_formats.o \
	vkms_crtc.o \
	vkms_composer.o \
	vkms_writeback.o \
	vkms_connector.o \
	vkms_config.o \
	vkms_configfs.o \
	vkms_colorop.o \
	vkms_luts.o

all: $(FEATURE_HEADER)
	$(MAKE) -C $(KDIR) M=$(CURDIR) $(KBUILD_TOOLCHAIN) modules
	@symbols="$$($(VKMS_NM) -a monitorize_vkms.ko)" || { \
		echo "could not inspect monitorize_vkms.ko exports" >&2; \
		exit 1; \
	}; \
	if printf '%s\n' "$$symbols" | grep -Eq '__ksymtab'; then \
		echo "monitorize_vkms.ko must not export kernel symbols" >&2; \
		exit 1; \
	fi

$(FEATURE_HEADER): FORCE $(ATOMIC_API_PROBE)
	$(SHELL) $(ATOMIC_API_PROBE) --kdir "$(KDIR)" --output "$@" $(PROBE_TOOLCHAIN)

clean:
	$(MAKE) -C $(KDIR) M=$(CURDIR) $(KBUILD_TOOLCHAIN) clean
	$(RM) $(FEATURE_HEADER)

FORCE:

.PHONY: all clean FORCE
