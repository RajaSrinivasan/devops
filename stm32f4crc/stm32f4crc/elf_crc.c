/* Compute memcrc-compatible CRCs for the flash contents of an STM32F4 ELF. */
#include <ctype.h>
#include <errno.h>
#include <inttypes.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>
#include "stm32_crc.h"
#include "elf_crc.h"

#define FLASH_BASE 0x08000000U
#define MAX_RANGE (16U * 1024U * 1024U)

typedef struct {
    char *name;
    uint32_t addr, size, offset;
    int alloc, content;
    uint32_t lma;
    int have_lma;
} Section;

typedef struct {
    uint32_t offset, vaddr, paddr, filesz, memsz;
} Load;

typedef struct {
    char *name;
    uint32_t value;
} Symbol;

typedef struct {
    uint8_t *file;
    size_t file_size;
    Section *sections;
    size_t nsections;
    Load *loads;
    size_t nloads;
    Symbol *symbols;
    size_t nsymbols;
} Image;

typedef struct {
    const char *name;
    const char *key;
    uint32_t start, size;
    uint32_t source;
    int stable;
} Row;

static char readelf_path[4096];

static void fail(const char *fmt, ...) {
    va_list ap;
    fflush(stdout);
    fprintf(stderr, "stm32f4crc: ");
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
    exit(1);
}

static void *xrealloc(void *p, size_t n) {
    void *q = realloc(p, n);
    if (!q) fail("out of memory");
    return q;
}

static char *xstrdup(const char *s) {
    char *q = strdup(s);
    if (!q) fail("out of memory");
    return q;
}

static int executable(const char *path) {
    struct stat st;
    return stat(path, &st) == 0 && S_ISREG(st.st_mode) && access(path, X_OK) == 0;
}

static int find_on_path(const char *program) {
    const char *path = getenv("PATH");
    if (!path) return 0;
    while (*path) {
        const char *end = strchr(path, ':');
        size_t len = end ? (size_t)(end - path) : strlen(path);
        if (len > 0 && len + strlen(program) + 2 < sizeof readelf_path) {
            memcpy(readelf_path, path, len);
            readelf_path[len] = '/';
            strcpy(readelf_path + len + 1, program);
            if (executable(readelf_path)) return 1;
        }
        if (!end) break;
        path = end + 1;
    }
    return 0;
}

static void locate_readelf(void) {
    const char *override = getenv("STM32F4CRC_READELF");
    if (override && *override) {
        if (strchr(override, '/')) {
            if (strlen(override) < sizeof readelf_path && executable(override)) {
                strcpy(readelf_path, override);
                return;
            }
        } else if (find_on_path(override)) {
            return;
        }
        fail("STM32F4CRC_READELF is not executable: %s", override);
    }
    if (find_on_path("arm-eabi-readelf")) return;

    const char *home = getenv("HOME");
    if (home && snprintf(readelf_path, sizeof readelf_path,
                         "%s/armelf/bin/arm-eabi-readelf", home) < (int)sizeof readelf_path
        && executable(readelf_path)) return;
    if (executable("/root/armelf/bin/arm-eabi-readelf")) {
        strcpy(readelf_path, "/root/armelf/bin/arm-eabi-readelf");
        return;
    }
    if (find_on_path("arm-none-eabi-readelf")) return;
    if (find_on_path("readelf")) return;
    fail("arm-eabi-readelf not found; add the ARM toolchain to PATH");
}

/* Run readelf without a shell, so any file name is passed literally. */
static char *run_readelf(const char *option, const char *file) {
    int fd[2];
    if (pipe(fd) != 0) fail("pipe: %s", strerror(errno));
    fflush(stdout);
    pid_t pid = fork();
    if (pid < 0) fail("fork: %s", strerror(errno));
    if (pid == 0) {
        close(fd[0]);
        if (dup2(fd[1], STDOUT_FILENO) < 0) _exit(126);
        close(fd[1]);
        setenv("LC_ALL", "C", 1);
        execl(readelf_path, readelf_path, option, "-W", file, (char *)NULL);
        _exit(127);
    }
    close(fd[1]);
    size_t len = 0, cap = 8192;
    char *buf = xrealloc(NULL, cap);
    for (;;) {
        if (cap - len < 4097) {
            cap *= 2;
            buf = xrealloc(buf, cap);
        }
        ssize_t n = read(fd[0], buf + len, cap - len - 1);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) fail("reading from readelf: %s", strerror(errno));
        if (n == 0) break;
        len += (size_t)n;
    }
    close(fd[0]);
    buf[len] = '\0';
    int status = 0;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) fail("waitpid: %s", strerror(errno));
    }
    if (!WIFEXITED(status) || WEXITSTATUS(status) != 0)
        fail("%s %s failed for %s", readelf_path, option, file);
    return buf;
}

static uint32_t hex32(const char *s) {
    char *end;
    errno = 0;
    unsigned long long v = strtoull(s, &end, 16);
    if (errno || end == s || *end || v > UINT32_MAX)
        fail("invalid ELF value: %s", s);
    return (uint32_t)v;
}

static int split_tokens(char *line, char **tok, int max) {
    int n = 0;
    char *save = NULL;
    for (char *p = strtok_r(line, " \t\r\n", &save); p && n < max;
         p = strtok_r(NULL, " \t\r\n", &save))
        tok[n++] = p;
    return n;
}

static int line_is_header(const char *p, const char *label, const char *value) {
    while (*p == ' ' || *p == '\t') p++;
    size_t n = strlen(label);
    if (strncmp(p, label, n) != 0) return 0;
    p += n;
    while (*p == ' ' || *p == '\t') p++;
    return strncmp(p, value, strlen(value)) == 0;
}

static void parse_headers(Image *im, const char *file) {
    char *out = run_readelf("-h", file);
    int elf32 = 0, little = 0, arm = 0, exec = 0;
    char *save = NULL;
    for (char *l = strtok_r(out, "\n", &save); l; l = strtok_r(NULL, "\n", &save)) {
        if (line_is_header(l, "Class:", "ELF32")) elf32 = 1;
        if (line_is_header(l, "Data:", "2's complement, little endian")) little = 1;
        if (line_is_header(l, "Machine:", "ARM")) arm = 1;
        if (line_is_header(l, "Type:", "EXEC") || line_is_header(l, "Type:", "DYN")) exec = 1;
    }
    free(out);
    if (!elf32 || !little || !arm || !exec)
        fail("%s is not a linked 32-bit little-endian ARM ELF", file);

    out = run_readelf("-l", file);
    for (char *l = strtok_r(out, "\n", &save); l; l = strtok_r(NULL, "\n", &save)) {
        if (strstr(l, "Section to Segment mapping:")) break;
        char *t[16];
        int n = split_tokens(l, t, 16);
        if (n >= 8 && strcmp(t[0], "LOAD") == 0 && strncmp(t[1], "0x", 2) == 0) {
            im->loads = xrealloc(im->loads, (im->nloads + 1) * sizeof *im->loads);
            Load *p = &im->loads[im->nloads++];
            p->offset = hex32(t[1]);
            p->vaddr = hex32(t[2]);
            p->paddr = hex32(t[3]);
            p->filesz = hex32(t[4]);
            p->memsz = hex32(t[5]);
            if ((uint64_t)p->offset + p->filesz > im->file_size)
                fail("truncated ELF: load segment extends past end of file");
        }
    }
    free(out);

    out = run_readelf("-S", file);
    for (char *l = strtok_r(out, "\n", &save); l; l = strtok_r(NULL, "\n", &save)) {
        char *p = l;
        while (*p == ' ') p++;
        if (*p != '[') continue;
        char *close_bracket = strchr(p, ']');
        if (!close_bracket || (!isdigit((unsigned char)p[1]) && p[1] != ' ')) continue;
        p = close_bracket + 1;
        if (p[0] == ' ' && p[1] == ' ') continue; /* Unnamed section. */
        char *t[32];
        int n = split_tokens(p, t, 32);
        /* Name Type Addr Off Size ES [Flg] Lk Inf Al. */
        if (n != 9 && n != 10) continue;
        im->sections = xrealloc(im->sections, (im->nsections + 1) * sizeof *im->sections);
        Section *s = &im->sections[im->nsections++];
        memset(s, 0, sizeof *s);
        s->name = xstrdup(t[0]);
        s->addr = hex32(t[2]);
        s->offset = hex32(t[3]);
        s->size = hex32(t[4]);
        const char *flags = n == 10 ? t[6] : "";
        s->alloc = strchr(flags, 'A') != NULL;
        s->content = strcmp(t[1], "NOBITS") != 0 && strcmp(t[1], "NULL") != 0;
        if (s->alloc && s->content && (uint64_t)s->offset + s->size > im->file_size)
            fail("truncated ELF: section %s extends past end of file", s->name);

        for (size_t i = 0; i < im->nloads; i++) {
            Load *ph = &im->loads[i];
            if (s->addr >= ph->vaddr &&
                (uint64_t)s->addr - ph->vaddr <= ph->memsz) {
                uint32_t delta = s->addr - ph->vaddr;
                if ((uint64_t)delta + s->size > ph->memsz) continue;
                if (s->content && s->size > 0 &&
                    (uint64_t)ph->offset + delta != s->offset) continue;
                s->lma = ph->paddr + delta;
                s->have_lma = 1;
                break;
            }
        }
    }
    free(out);

    out = run_readelf("-s", file);
    for (char *l = strtok_r(out, "\n", &save); l; l = strtok_r(NULL, "\n", &save)) {
        char *t[10];
        int n = split_tokens(l, t, 10);
        if (n < 8) continue;
        size_t k = strlen(t[0]);
        if (k < 2 || t[0][k - 1] != ':' || !isdigit((unsigned char)t[0][0])) continue;
        if (strncmp(t[7], "__", 2) != 0 || strcmp(t[6], "UND") == 0) continue;
        im->symbols = xrealloc(im->symbols, (im->nsymbols + 1) * sizeof *im->symbols);
        im->symbols[im->nsymbols].name = xstrdup(t[7]);
        im->symbols[im->nsymbols].value = hex32(t[1]);
        im->nsymbols++;
    }
    free(out);
}

static int symbol(const Image *im, const char *name, uint32_t *value) {
    for (size_t i = 0; i < im->nsymbols; i++) {
        if (strcmp(im->symbols[i].name, name) == 0) {
            *value = im->symbols[i].value;
            return 1;
        }
    }
    return 0;
}

static const Section *section(const Image *im, const char *name) {
    for (size_t i = 0; i < im->nsections; i++)
        if (strcmp(im->sections[i].name, name) == 0) return &im->sections[i];
    return NULL;
}

static int fallback_used;

static void boundary(const Image *im, const char *name, uint32_t *value,
                     const Section *fallback, int end) {
    if (symbol(im, name, value)) return;
    if (!fallback) fail("cannot determine %s: symbol and corresponding section are missing", name);
    fallback_used = 1;
    if (end) {
        uint64_t v = (uint64_t)fallback->addr + fallback->size;
        if (v > UINT32_MAX) fail("section %s overflows address space", fallback->name);
        *value = (uint32_t)v;
    } else {
        *value = fallback->addr;
    }
}

static void add_row(Row *rows, int *n, const char *name, const char *key,
                    uint32_t start, uint32_t end, int stable) {
    if (end < start) fail("segment %s ends before it starts", name);
    Row *r = &rows[(*n)++];
    r->name = name;
    r->key = key;
    r->start = start;
    r->size = end - start;
    r->source = start;
    r->stable = stable;
}

static int initialized(const Image *im, const char *prefix, const char *secname,
                       uint32_t default_addr, uint32_t *start, uint32_t *end,
                       uint32_t *load) {
    const Section *s = section(im, secname);
    char a[64], b[64], c[64];
    snprintf(a, sizeof a, "__%s_start", prefix);
    snprintf(b, sizeof b, "__%s_end", prefix);
    snprintf(c, sizeof c, "__%s_load", prefix);
    Section empty;
    memset(&empty, 0, sizeof empty);
    empty.addr = default_addr;
    empty.name = (char *)secname;
    const Section *fb = s ? s : &empty;
    boundary(im, a, start, fb, 0);
    boundary(im, b, end, fb, 1);
    if (*end < *start) fail("segment %s ends before it starts", secname);
    if (!symbol(im, c, load)) {
        if (*end == *start) {
            uint32_t data_load, data_start, data_end;
            if (*start && s && s->have_lma)
                *load = s->lma;
            else if (strcmp(prefix, "ccmdata") == 0 &&
                     symbol(im, "__data_load", &data_load) &&
                     symbol(im, "__data_start", &data_start) &&
                     symbol(im, "__data_end", &data_end) && data_end >= data_start)
                *load = data_load + (data_end - data_start);
            else
                *load = 0;
            return 1;
        }
        fallback_used = 1;
        if (!s) fail("cannot determine %s", c);
        if (s->have_lma) {
            *load = s->lma + (*start - s->addr);
        } else if (im->nloads == 0) {
            /* An ELF without program headers stores no separate load address. */
            *load = *start;
        } else {
            fail("cannot determine %s", c);
        }
    }
    if ((uint64_t)*load + (*end - *start) > UINT32_MAX)
        fail("load range of %s overflows address space", secname);
    return 1;
}

/* Find the file bytes stored at a flash load address. */
static int chunk_at(const Image *im, uint32_t addr, uint32_t limit,
                    const uint8_t **data, uint32_t *count) {
    for (size_t i = 0; i < im->nloads; i++) {
        const Load *p = &im->loads[i];
        if (addr >= p->paddr && addr - p->paddr < p->filesz) {
            uint32_t delta = addr - p->paddr;
            *data = im->file + p->offset + delta;
            *count = p->filesz - delta;
            if (*count > limit) *count = limit;
            return 1;
        }
    }
    for (size_t i = 0; i < im->nsections; i++) {
        const Section *s = &im->sections[i];
        if (!s->alloc || !s->content || !s->size) continue;
        uint32_t base = s->have_lma ? s->lma : s->addr;
        if (addr >= base && addr - base < s->size) {
            uint32_t delta = addr - base;
            *data = im->file + s->offset + delta;
            *count = s->size - delta;
            if (*count > limit) *count = limit;
            return 1;
        }
    }
    return 0;
}

static uint32_t row_crc(const Image *im, const Row *r) {
    if (r->size > MAX_RANGE) fail("segment %s is too large", r->name);
    uint8_t *data = xrealloc(NULL, (size_t)r->size + 3);
    uint32_t done = 0;
    while (done < r->size) {
        const uint8_t *p;
        uint32_t count;
        uint64_t addr = (uint64_t)r->source + done;
        if (addr <= UINT32_MAX &&
            chunk_at(im, (uint32_t)addr, r->size - done, &p, &count)) {
            memcpy(data + done, p, count);
        } else {
            /* Without program headers, alignment gaps between sections are
               treated as zero fill, as in the GNU linker default. */
            uint64_t next = UINT64_MAX;
            int previous = 0;
            if (im->nloads == 0) {
                for (size_t i = 0; i < im->nsections; i++) {
                    const Section *s = &im->sections[i];
                    if (!s->alloc || !s->content || !s->size) continue;
                    if (s->addr > addr && s->addr < next) next = s->addr;
                    if ((uint64_t)s->addr + s->size <= addr) previous = 1;
                }
            }
            uint64_t range_end = (uint64_t)r->source + r->size;
            if (addr > UINT32_MAX || im->nloads != 0 || !previous ||
                (next == UINT64_MAX && !(addr >= FLASH_BASE && range_end <= (uint64_t)FLASH_BASE + 0x00100000U)))
                fail("no file content for %s at 0x%08" PRIX32, r->name, (uint32_t)addr);
            if (next > range_end) next = range_end;
            count = (uint32_t)(next - addr);
            memset(data + done, 0, count);
        }
        done += count;
    }

    /* toolkit.crc reads little-endian words and zero-pads the final word. */
    uint32_t crc = 0xFFFFFFFF;
    size_t padded = ((size_t)r->size + 3) & ~(size_t)3;
    memset(data + r->size, 0, padded - r->size);
    for (size_t i = 0; i < padded; i += 4) {
        uint32_t word = (uint32_t)data[i] |
                        (uint32_t)data[i + 1] << 8 |
                        (uint32_t)data[i + 2] << 16 |
                        (uint32_t)data[i + 3] << 24;
        crc = stm32_crc32_word(crc, word);
    }
    free(data);
    return crc;
}

static void print_row(const Image *im, const Row *r) {
    char start[16], size[16], crc[16];
    snprintf(start, sizeof start, "0x%08" PRIX32, r->start);
    snprintf(size, sizeof size, "%" PRIu32, r->size);
    if (r->size == 0)
        strcpy(crc, "-");
    else if (!r->stable)
        strcpy(crc, "n/a");
    else
        snprintf(crc, sizeof crc, "0x%08" PRIX32, row_crc(im, r));
    if (strlen(r->name) >= 16)
        /* Separate the long name; keep the size and CRC columns aligned. */
        printf("%s %-10s%8s  %s\n", r->name, start, size, crc);
    else
        printf("%-16s%-11s%8s  %s\n", r->name, start, size, crc);
}

int elf_crc_main(int argc, char **argv) {
    if (argc != 3 && argc != 4) {
        fprintf(stderr, "usage: %s --elf FILE [SEGMENT]\n"
                "SEGMENT: code, text, other, rodata, data, data-flash, ccmdata,\n"
                "         ccmdata-flash, bss, irq, stack, heap\n", argv[0]);
        return 2;
    }
    Image im;
    memset(&im, 0, sizeof im);
    char *file = realpath(argv[2], NULL);
    if (!file) fail("%s: %s", argv[2], strerror(errno));
    struct stat st;
    if (stat(file, &st) != 0 || !S_ISREG(st.st_mode))
        fail("%s is not a regular file", argv[2]);
    FILE *f = fopen(file, "rb");
    if (!f) fail("%s: %s", argv[2], strerror(errno));
    if (st.st_size < 4) fail("%s is not an ELF file", argv[2]);
    im.file_size = (size_t)st.st_size;
    im.file = xrealloc(NULL, im.file_size);
    if (fread(im.file, 1, im.file_size, f) != im.file_size)
        fail("cannot read %s", argv[2]);
    fclose(f);
    if (memcmp(im.file, "\177ELF", 4) != 0) fail("%s is not an ELF file", argv[2]);

    locate_readelf();
    parse_headers(&im, file);

    /* An ELF without program headers loses the sections' load addresses.
       Recover those of initialized data from the linker symbols. */
    if (im.nloads == 0) {
        const char *prefixes[] = {"data", "ccmdata"};
        for (size_t i = 0; i < 2; i++) {
            char secname[32], startname[32], loadname[32];
            uint32_t s, l;
            snprintf(secname, sizeof secname, ".%s", prefixes[i]);
            snprintf(startname, sizeof startname, "__%s_start", prefixes[i]);
            snprintf(loadname, sizeof loadname, "__%s_load", prefixes[i]);
            for (size_t j = 0; j < im.nsections; j++) {
                Section *sec = &im.sections[j];
                if (strcmp(sec->name, secname) == 0) {
                    if (symbol(&im, loadname, &l)) {
                        if (!symbol(&im, startname, &s)) s = sec->addr;
                        sec->lma = l + (sec->addr - s);
                        sec->have_lma = 1;
                    } else if (sec->size > 0) {
                        sec->alloc = 0; /* Unknown load address; do not guess. */
                    }
                }
            }
        }
    }

    const Section *text = section(&im, ".text");
    if (im.nsections && (!text || text->addr != FLASH_BASE) &&
        !symbol(&im, "__rom_end", &(uint32_t){0}))
        fail("%s is not an STM32F4 image starting at 0x08000000", argv[2]);
    if (text && text->addr != FLASH_BASE)
        fail("%s: .text starts at 0x%08" PRIX32 ", expected 0x08000000", argv[2], text->addr);

    const Section *rom = section(&im, ".rodata");
    Section derived;
    if (!rom) {
        /* Without .rodata, the last allocated flash section before initialized
           data ends the code-and-constants range. */
        memset(&derived, 0, sizeof derived);
        int found = 0;
        uint64_t last = FLASH_BASE;
        for (size_t i = 0; i < im.nsections; i++) {
            const Section *s = &im.sections[i];
            if (!s->alloc || !s->content || !s->size) continue;
            if (s->addr >= FLASH_BASE && s->addr < FLASH_BASE + 0x00100000U) {
                uint64_t e = (uint64_t)s->addr + s->size;
                if (e > last) last = e;
                found = 1;
            }
        }
        if (found) {
            derived.name = "flash";
            derived.addr = FLASH_BASE;
            derived.size = (uint32_t)(last - FLASH_BASE);
            rom = &derived;
        }
    }

    uint32_t rom_end, text_end = 0, rodata_start = 0;
    boundary(&im, "__rom_end", &rom_end, rom, 1);
    /* Only split where the firmware does: both optional linker symbols. */
    int split = symbol(&im, "__text_end", &text_end) && text_end != 0 &&
                symbol(&im, "__rodata_start", &rodata_start) && rodata_start != 0;

    Row rows[16];
    int n = 0;
    Row whole = {"code+const", "code", FLASH_BASE, 0, FLASH_BASE, 1};
    if (rom_end < FLASH_BASE) fail("__rom_end is before the start of flash");
    whole.size = rom_end - FLASH_BASE;
    if (split) {
        if (text_end < FLASH_BASE || rodata_start < text_end || rom_end < rodata_start)
            fail("invalid .text/.rodata boundaries");
        add_row(rows, &n, ".text", "text", FLASH_BASE, text_end, 1);
        if (rodata_start > text_end)
            add_row(rows, &n, "flash other", "other", text_end, rodata_start, 1);
        add_row(rows, &n, ".rodata", "rodata", rodata_start, rom_end, 1);
    } else {
        rows[n++] = whole;
    }

    uint32_t a, b, load;
    initialized(&im, "data", ".data", 0x20000000U, &a, &b, &load);
    add_row(rows, &n, ".data (ram)", "data", a, b, 1);
    rows[n - 1].source = load;
    add_row(rows, &n, ".data (flash)", "data-flash", load, load + (b - a), 1);

    initialized(&im, "ccmdata", ".ccmdata", 0x10000000U, &a, &b, &load);
    add_row(rows, &n, ".ccmdata", "ccmdata", a, b, 1);
    rows[n - 1].source = load;
    add_row(rows, &n, ".ccmdata (flash)", "ccmdata-flash", load, load + (b - a), 1);

    static const struct {
        const char *name, *key, *start, *end;
    } ram[] = {
        {".bss", "bss", "__bss_start", "__bss_end"},
        {"irq stacks", "irq", "__interrupt_stack_start", "__interrupt_stack_end"},
        {"main stack", "stack", "__stack_start", "__stack_end"},
        {"heap (free)", "heap", "__heap_start", "__heap_end"},
    };
    int missing_ram = 0;
    for (size_t i = 0; i < sizeof ram / sizeof ram[0]; i++) {
        if (symbol(&im, ram[i].start, &a) && symbol(&im, ram[i].end, &b)) {
            add_row(rows, &n, ram[i].name, ram[i].key, a, b, 0);
        } else {
            missing_ram = 1;
        }
    }
    if (fallback_used)
        fprintf(stderr, "stm32f4crc: note: some linker symbols are missing; used section and program headers\n");
    if (missing_ram)
        fprintf(stderr, "stm32f4crc: note: omitted RAM-only segments whose boundaries require linker symbols\n");

    const char *filter = argc == 4 ? argv[3] : NULL;
    if (filter && split && strcmp(filter, "code") == 0) {
        rows[0] = whole;
        n = 1;
        filter = "code";
    }
    if (filter) {
        int found = 0;
        for (int i = 0; i < n; i++)
            if (strcmp(rows[i].key, filter) == 0 || strcmp(rows[i].name, filter) == 0)
                found = 1;
        if (!found) {
            fprintf(stderr, "stm32f4crc: unknown or unavailable segment '%s'\nAvailable:", filter);
            for (int i = 0; i < n; i++) fprintf(stderr, " %s", rows[i].key);
            if (split) fprintf(stderr, " code");
            fputc('\n', stderr);
            return 2;
        }
    }

    printf("CRC: STM32 CRC-32 (0x04C11DB7), N=1\n");
    printf("%s\n", "Segment         Start         Size   CRC");
    uint64_t total = 0;
    for (int i = 0; i < n; i++) {
        if (filter && strcmp(rows[i].key, filter) != 0 && strcmp(rows[i].name, filter) != 0)
            continue;
        print_row(&im, &rows[i]);
        total += rows[i].size;
    }
    char total_text[32];
    snprintf(total_text, sizeof total_text, "%" PRIu64, total);
    printf("%-16s%-11s%8s  -\n", "Total", "-", total_text);
    printf("Data rows show initial contents from the ELF; RAM-only segments are n/a.\n");

    for (size_t i = 0; i < im.nsections; i++) free(im.sections[i].name);
    for (size_t i = 0; i < im.nsymbols; i++) free(im.symbols[i].name);
    free(im.sections);
    free(im.loads);
    free(im.symbols);
    free(im.file);
    free(file);
    return 0;
}
