.SUFFIXES: .c .o .obj .a .lib .dll .exe .def .map

TARGET := i686-pc-os2-emx

CC := $(TARGET)-g
CFLAGS := -g

CXX := $(TARGET)-g++
CXXFLAGS := -g

LD := $(CXX)
LDFLAGS :=

RM := rm -f

%.o: %.c
	$(CC) $(CFLAGS) -c -o $@ $<

%.obj: %.c
	$(CC) $(CFLAGS) -Zomf -c -o $@ $<

%.o: %.cpp
	$(CXX) $(CXXFLAGS) -c -o $@ $<

%.obj: %.cpp
	$(CXX) $(CXXFLAGS) -Zomf -c -o $@ $<

.PHONY: all test clean

all: test

test: systemmain-aout.exe systemmain-omf.exe

systemmain-aout.exe: systemmain.o systemfunc.o
	$(LD) $(LDFLAGS) -Zmap -Zsym -o $@ $^

systemmain-omf.exe: systemmain.obj systemfunc.obj
	$(LD) $(LDFLAGS) -Zomf -Zmap -Zsym -o $@ $^

clean:
	$(RM) *.o *.obj *.a *.lib *.dll *.exe *.def *.map *.sym
