FROM ubuntu:latest

ARG PASSWORD="devops"
ARG VS_CODE_SERVER_PORT=8800
ARG WGET_ARGS="-q --show-progress --progress=bar:force:noscroll"
ARG TARGETARCH
ARG TARGETOS
ARG ALRBINBASE="https://github.com/alire-project/alire/releases/download/v2.1.0/alr-2.1.0-bin"

# Set default shell during Docker image build to bash
SHELL [ "/bin/bash" , "-c" ]

# Base requirements.
RUN ln -fs /usr/share/zoneinfo/America/New_York /etc/localtime 
RUN apt-get update && \
    apt-get install -y \
        nano \
        curl \
        wget \
        git \
        sudo \
        tzdata \
        unzip \
        build-essential \
        openssh-server && \
    apt-get clean

# Install Python + pip
RUN apt-get install -y python3 python3-pip && \
    apt-get clean

# Set root password
RUN echo "root:${PASSWORD}" | chpasswd
# Allow root login and password authentication
RUN sed -i 's/#PermitRootLogin prohibit-password/PermitRootLogin yes/' /etc/ssh/sshd_config
RUN sed -i 's/#PasswordAuthentication yes/PasswordAuthentication yes/' /etc/ssh/sshd_config


ENV HOME=/root
RUN echo $HOME
RUN mkdir $HOME/Prj
RUN mkdir $HOME/bin
ENV PATH="$HOME/bin:$PATH"

RUN if [ "$TARGETARCH" = "arm64" ]; then \
        wget $ALRBINBASE-aarch64-$TARGETOS.zip -O alr.zip; \
    fi; \
    if [ "$TARGETARCH" = "amd64" ]; then \
        wget $ALRBINBASE-x86_64-$TARGETOS.zip -O alr.zip; \
    fi
RUN unzip alr.zip 
RUN mv bin/alr $HOME/bin

ENV PROJECTS=$HOME/Prj
WORKDIR $PROJECTS

# Build the native tools



RUN alr -n install gnat_native gprbuild
RUN alr -n toolchain --select gnat_native gprbuild

# Ada formatter used by `codemd -g` / `--gnatformat`. The prebuilt Alire
# crate avoids compiling libadalang. 26.0.0 is the version toolkit CI pins.
# `alr install` writes $HOME/.alire/bin, which is not on PATH, so the
# binary is copied into $HOME/bin with the other toolkit tools.
RUN alr -n install gnatformat_bin=26.0.0 \
    && install -m 0755 "$HOME/.alire/bin/gnatformat" "$HOME/bin/gnatformat" \
    && command -v gnatformat \
    && gnatformat --version

# CI sets TOOLKIT_CACHEBUST to a unique value each run so BuildKit reclones
# toolkit main instead of reusing a cached checkout.
ARG TOOLKIT_CACHEBUST=local
RUN echo "toolkit cache bust: ${TOOLKIT_CACHEBUST}" \
    && git clone --branch main https://github.com/RajaSrinivasan/toolkit.git \
    && echo "toolkit revision: $(git -C toolkit rev-parse HEAD)"
RUN cd toolkit/adalib; alr -n build
RUN cd toolkit/utilities; python3 buildall.py; cp bin/* $HOME/bin



COPY stm32f4crc/stm32f4crc $PROJECTS/stm32f4crc
RUN cd $PROJECTS/stm32f4crc; gcc -o stm32f4crc *.c ; cp stm32f4crc $HOME/bin

RUN apt-get install -y \
    usbutils \
    openocd \
    stlink-tools

# Pin the ARM toolchain. RP2350 runtime 16.1.0 needs gnat_arm_elf ^16, and
# stm32disco currently builds with 16.1.0. An unpinned install would move
# again the next time the Alire index publishes a newer compiler.
RUN alr -n install --prefix=$HOME/armelf gnat_arm_elf=16.1.0 gprbuild
RUN alr -n toolchain --select gnat_arm_elf gprbuild

# Pico 2 tools from Raspberry Pi pico-sdk-tools v2.3.1-0.
# Raspberry Pi OpenOCD stays under /opt/rpi-openocd and is started with
# openocd-rp, so the distro openocd and stlink tools used for STM32 stay first
# on PATH.
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        libusb-1.0-0 \
        libudev1 \
        libftdi1-2 \
        libhidapi-hidraw0 && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*
RUN set -eux; \
    case "${TARGETARCH:-amd64}" in \
        amd64) pico_arch=x86_64 ;; \
        arm64) pico_arch=aarch64 ;; \
        *) echo "unsupported TARGETARCH=$TARGETARCH" >&2; exit 1 ;; \
    esac; \
    base="https://github.com/raspberrypi/pico-sdk-tools/releases/download/v2.3.1-0"; \
    wget -q "$base/picotool-2.3.1-${pico_arch}-lin.tar.gz" -O /tmp/picotool.tgz; \
    wget -q "$base/openocd-0.12.0+dev-${pico_arch}-lin.tar.gz" -O /tmp/rpi-openocd.tgz; \
    mkdir -p /tmp/picotool /opt/rpi-openocd; \
    tar -xzf /tmp/picotool.tgz -C /tmp/picotool; \
    install -m 0755 /tmp/picotool/picotool/picotool /usr/local/bin/picotool; \
    tar -xzf /tmp/rpi-openocd.tgz -C /opt/rpi-openocd; \
    printf '%s\n' '#!/bin/sh' 'exec /opt/rpi-openocd/openocd -s /opt/rpi-openocd/scripts "$@"' > /usr/local/bin/openocd-rp; \
    chmod 0755 /usr/local/bin/openocd-rp; \
    rm -rf /tmp/picotool /tmp/picotool.tgz /tmp/rpi-openocd.tgz; \
    picotool version; \
    openocd-rp --version; \
    command -v openocd; \
    openocd --version

RUN ssh-keygen -A

EXPOSE 22
CMD ["/usr/sbin/sshd" , "-D"]
