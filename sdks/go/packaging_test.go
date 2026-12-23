package usagegate

import (
	"archive/zip"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

const packagedVersion = "v0.1.0"

// TestPublishedModules installs the modules the way a user does: from a module proxy, into a
// module outside the repository, without replace directives. It needs no network, because the
// proxies are a directory with the packed modules and the local download cache.
func TestPublishedModules(t *testing.T) {
	if testing.Short() {
		t.Skip("builds a program with a fresh module cache")
	}
	for _, module := range []string{"ugopenai", "uganthropic"} {
		if _, err := os.Stat(module); err != nil {
			t.Skip("the sub-modules are only present in the repository")
		}
	}
	if _, err := exec.LookPath("go"); err != nil {
		t.Skip(err)
	}
	cache, err := exec.Command("go", "env", "GOMODCACHE").Output()
	if err != nil {
		t.Fatal(err)
	}
	proxy, project, modules := t.TempDir(), t.TempDir(), t.TempDir()
	for _, module := range []string{"", "ugopenai", "uganthropic"} {
		if err := pack(proxy, module); err != nil {
			t.Fatal(err)
		}
	}
	const base = "github.com/Yazeedx0/usagegate/sdks/go"
	files := map[string]string{
		"go.mod": "module example.com/app\n\ngo 1.26.0\n",
		"main.go": `package main

import (
	"context"
	"fmt"
	"os"

	"github.com/anthropics/anthropic-sdk-go"
	"github.com/openai/openai-go/v4"

	usagegate "` + base + `"
	"` + base + `/uganthropic"
	"` + base + `/ugopenai"
)

func main() {
	ug, err := usagegate.New(usagegate.Config{ServerURL: os.Args[2], APIKey: "k", SpoolDir: os.Args[1]})
	if err != nil {
		panic(err)
	}
	defer ug.Close(context.Background())
	_ = openai.NewClient(ugopenai.Options(ug, usagegate.GuardOptions{})...)
	_ = anthropic.NewClient(uganthropic.Options(ug, usagegate.GuardOptions{})...)
	quote, err := ug.Quote("openai", "embeddings", []byte(` + "`{\"model\":\"text-embedding-3-small\",\"input\":\"hello\"}`" + `))
	if err != nil {
		panic(err)
	}
	fmt.Println("quoted", quote.Model, quote.HoldNano > 0)
}
`,
	}
	for name, content := range files {
		if err := os.WriteFile(filepath.Join(project, name), []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	server := newMeterServer(t)
	run := func(name string, arguments ...string) string {
		t.Helper()
		command := exec.Command(name, arguments...)
		command.Dir = project
		command.Env = append(os.Environ(), "GOWORK=off", "GOSUMDB=off", "GONOPROXY=none", "GOPRIVATE=", "GOFLAGS=-modcacherw -mod=mod",
			"GOMODCACHE="+modules, "CGO_ENABLED=0",
			"GOPROXY=file://"+proxy+",file://"+filepath.Join(strings.TrimSpace(string(cache)), "cache", "download"))
		output, err := command.CombinedOutput()
		if err != nil {
			t.Fatalf("%s %v: %v\n%s", name, arguments, err, output)
		}
		return string(output)
	}
	run("go", "get", base+"@"+packagedVersion, base+"/ugopenai@"+packagedVersion, base+"/uganthropic@"+packagedVersion)
	run("go", "build", "-p", "1", "-o", "app", ".") // the provider SDKs need gigabytes to compile
	if output := run(filepath.Join(project, "app"), t.TempDir(), server.URL); !strings.Contains(output, "quoted resolved true") {
		t.Errorf("the installed program printed %q", output)
	}
}

// pack writes one module into a file-system module proxy.
func pack(proxy, module string) error {
	path := "github.com/Yazeedx0/usagegate/sdks/go"
	root := "."
	if module != "" {
		path, root = path+"/"+module, module
	}
	dir := filepath.Join(proxy, strings.Replace(filepath.FromSlash(path), "Yazeedx0", "!yazeedx0", 1), "@v")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	definition, err := os.ReadFile(filepath.Join(root, "go.mod"))
	if err != nil {
		return err
	}
	archive, err := os.Create(filepath.Join(dir, packagedVersion+".zip"))
	if err != nil {
		return err
	}
	defer archive.Close()
	writer := zip.NewWriter(archive)
	err = filepath.WalkDir(root, func(name string, item fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if item.IsDir() {
			if _, nested := os.Stat(filepath.Join(name, "go.mod")); nested == nil && name != root {
				return fs.SkipDir // a module zip never contains nested modules
			}
			return nil
		}
		relative, err := filepath.Rel(root, name)
		if err != nil {
			return err
		}
		source, err := os.Open(name)
		if err != nil {
			return err
		}
		defer source.Close()
		target, err := writer.Create(fmt.Sprintf("%s@%s/%s", path, packagedVersion, filepath.ToSlash(relative)))
		if err != nil {
			return err
		}
		_, err = io.Copy(target, source)
		return err
	})
	return errors.Join(err, writer.Close(),
		os.WriteFile(filepath.Join(dir, packagedVersion+".mod"), definition, 0o600),
		os.WriteFile(filepath.Join(dir, packagedVersion+".info"), []byte(`{"Version":"`+packagedVersion+`","Time":"2026-01-01T00:00:00Z"}`), 0o600))
}
