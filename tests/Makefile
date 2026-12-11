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

.PHONY: all test test-gcc test-g++ test-dll test-pm test-autotools test-meson \
        test-cmake test-kdllar test-linkage

all: test

test: test-gcc test-g++ test-dll test-pm test-autotools test-meson test-cmake \
      test-kdllar test-linkage

test-gcc: hello-aout.exe hello-omf.exe

test-g++: xcpt-aout.exe xcpt-omf.exe fenv-aout.exe fenv-omf.exe

test-dll:
	$(MAKE) -C dll PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

test-pm:
	$(MAKE) -C pm PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

test-autotools:
	$(MAKE) -C autotools PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

.PHONY: install-lib

install-lib:
	if test ! -f $(TARGETINCDIR)/pthread.h \
	   || test ! -f $(TARGETINCDIR)/os2tk45/os2.h \
	   || test ! -f $(TARGETINCDIR)/kai.h ; then \
	  ./installlib.sh; \
	fi

test-meson: | install-lib
	$(MAKE) -C meson PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

test-cmake: | install-lib
	$(MAKE) -C cmake PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

test-kdllar:
	$(MAKE) -C kdllar PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

test-linkage:
	$(MAKE) -C linkage PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

.PHONY: clean clean-gcc clean-g++ clean-dll clean-pm clean-autotools \
        clean-meson clean-cmake clean-kdllar clean-linkage

clean: clean-gcc clean-g++ clean-dll clean-pm clean-autotools clean-meson \
       clean-cmake clean-kdllar clean-linkage

clean-gcc:
	$(RM) *.o *.obj *.exe *.map *.sym

clean-g++:
	$(RM) *.o *.obj *.exe *.map *.sym

clean-dll:
	$(MAKE) -C dll clean PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

clean-pm:
	$(MAKE) -C pm clean PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

clean-autotools:
	-$(MAKE) -C autotools clean PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

clean-meson:
	-$(MAKE) -C meson clean PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

clean-cmake:
	-$(MAKE) -C cmake clean PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

clean-kdllar:
	$(MAKE) -C kdllar clean PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)

clean-linkage:
	$(MAKE) -C linkage clean PREFIXROOT=$(PREFIXROOT) PREFIX=$(PREFIX) TARGET=$(TARGET)
