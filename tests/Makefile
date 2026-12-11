.SUFFIXES: .c .cpp .h .o .obj .exe .map

PREFIXROOT := $(HOME)
PREFIX := $(PREFIXROOT)/opt/os2emx
TARGET := i686-pc-os2-emx
TARGETINCDIR := $(PREFIX)/$(TARGET)/include

export PATH := $(PREFIX)/bin:$(PATH)

CC := $(TARGET)-gcc
CXX := $(TARGET)-g++
CFLAGS := -g
CXXFLAGS := -g

LD := $(CXX)
LDFLAGS :=

RM := rm -f

# Do not remove temporary files
.SECONDARY:

%.o: %.c
	$(CC) $(CFLAGS) -c -o $@ $<

%.obj: %.c
	$(CC) $(CFLAGS) -Zomf -c -o $@ $<

%.o: %.cpp
	$(CXX) $(CXXFLAGS) -c -o $@ $<

%.obj: %.cpp
	$(CXX) $(CXXFLAGS) -Zomf -c -o $@ $<

%-aout.exe: %.o
	$(LD) $(LDFLAGS) -Zmap -Zsym -o $@ $<

%-omf.exe: %.obj
	$(LD) $(LDFLAGS) -Zomf -Zmap -Zsym -o $@ $<

SUBTESTS := test-dll test-pm test-autotools test-meson test-cmake test-kdllar \
            test-linkage

ALLTESTS := test-gcc test-g++ $(SUBTESTS)

.PHONY: all test $(ALLTESTS)

all: test

test: $(ALLTESTS)

test-gcc: hello-aout.exe hello-omf.exe

test-g++: xcpt-aout.exe xcpt-omf.exe fenv-aout.exe fenv-omf.exe

.PHONY: install-lib

install-lib:
	if test ! -f $(TARGETINCDIR)/pthread.h \
	   || test ! -f $(TARGETINCDIR)/os2tk45/os2.h \
	   || test ! -f $(TARGETINCDIR)/kai.h ; then \
	  ./installlib.sh; \
	fi

test-meson: | install-lib

test-cmake: | install-lib

$(SUBTESTS): test-%:
	$(MAKE) -C "$*" PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

SUBCLEANS := clean-dll clean-pm clean-autotools clean-meson clean-cmake \
             clean-kdllar clean-linkage

ALLCLEANS := clean-gcc clean-g++ $(SUBCLEANS)

.PHONY: clean $(ALLCLEANS)

clean: $(ALLCLEANS)

clean-gcc \
clean-g++:
	$(RM) *.o *.obj *.exe *.map *.sym

$(SUBCLEANS): clean-%:
	$(MAKE) -C "$*" clean PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)
