package store

import (
	"bytes"
	"context"
	"errors"
	"net/url"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/kubebao/openbao-operator-console/internal/config"
	"github.com/kubebao/openbao-operator-console/internal/fleet"
	"github.com/kubebao/openbao-operator-console/internal/localauth"
	"github.com/kubebao/openbao-operator-console/internal/settings"
)

// TestPostgresMajorFixture is driven by the hosted disposable-volume rehearsal.
// Each phase is a separate process, so verification cannot reuse in-memory state.
func TestPostgresMajorFixture(t *testing.T) {
	phase := os.Getenv("CONSOLE_POSTGRES_QUALIFICATION_PHASE")
	if phase == "" {
		t.Skip("hosted PostgreSQL major-upgrade fixture only")
	}
	dsn := os.Getenv("CONSOLE_TEST_DATABASE_URL")
	endpoint, err := url.Parse(dsn)
	if err != nil || endpoint.Host != "127.0.0.1:5432" || endpoint.Path != "/console_test" ||
		os.Getenv("GITHUB_ACTIONS") != "true" || os.Getenv("RUNNER_ENVIRONMENT") != "github-hosted" {
		t.Fatal("qualification requires the disposable hosted database")
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	if phase == "backup" {
		directory := os.Getenv("CONSOLE_POSTGRES_QUALIFICATION_DIRECTORY")
		if directory == "" {
			t.Fatal("missing private backup directory")
		}
		if _, err := MaintainPostgres(ctx, dsn, "backup", filepath.Join(directory, "state.dump")); err != nil {
			t.Fatal(err)
		}
		return
	}
	p, err := Open(ctx, dsn, 7*24*time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	switch phase {
	case "seed":
		seedPostgresMajorFixture(t, ctx, p)
	case "verify", "advance", "verify-advanced":
		revision := int64(1)
		if phase == "verify-advanced" {
			revision = 2
		}
		verifyPostgresMajorFixture(t, ctx, p, revision)
		if phase == "advance" {
			service, err := settings.Open(ctx, p, testKey, nil)
			if err != nil {
				t.Fatal(err)
			}
			configuration, revision := service.Current()
			configuration.MaxBackupAgeHours = 12
			if _, err := service.Save(ctx, revision, configuration, "admin", "Synthetic post-migration update"); err != nil {
				t.Fatal(err)
			}
			if _, err := service.Save(ctx, revision, configuration, "admin", "Stale update"); !errors.Is(err, settings.ErrConflict) {
				t.Fatal("stale configuration write was accepted", err)
			}
			now := time.Date(2026, 12, 1, 12, 2, 0, 0, time.UTC)
			if err := p.Apply(ctx, Batch{
				Connection: fleet.Connection{ID: "test", Collection: "current", LastAttemptAt: now},
				Deployments: []fleet.Deployment{{
					ID: "synthetic-bao", ConnectionID: "test", Namespace: "team", ResourceVersion: "3", Health: "healthy",
					Evidence: fleet.Evidence{Collection: "current", CollectedAt: now},
				}},
			}); err != nil {
				t.Fatal(err)
			}
		}
	default:
		t.Fatal("unknown qualification phase")
	}
}

func seedPostgresMajorFixture(t *testing.T, ctx context.Context, p *Postgres) {
	t.Helper()
	if _, err := settings.Open(ctx, p, testKey, new(renewableSeed())); err != nil {
		t.Fatal(err)
	}
	if err := p.CreateLocalCredential(ctx, localauth.Record{
		AccountID: "synthetic-account", Revision: 1, Payload: []byte("synthetic-opaque-credential"),
	}); err != nil {
		t.Fatal(err)
	}
	now := time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)
	deployment := fleet.Deployment{
		ID: "synthetic-bao", ConnectionID: "test", Namespace: "team", ResourceVersion: "1", Health: "healthy",
		Evidence: fleet.Evidence{Collection: "current", CollectedAt: now},
	}
	if err := p.Apply(ctx, Batch{
		Connection:  fleet.Connection{ID: "test", Collection: "current", LastAttemptAt: now},
		Deployments: []fleet.Deployment{deployment},
	}); err != nil {
		t.Fatal(err)
	}
	// Retain a last-known projection, history, and scoped failure activity.
	if err := p.Apply(ctx, Batch{Connection: fleet.Connection{
		ID: "test", Collection: "denied", LastAttemptAt: now.Add(time.Minute),
	}}); err != nil {
		t.Fatal(err)
	}
}

func verifyPostgresMajorFixture(t *testing.T, ctx context.Context, p *Postgres, revision int64) {
	t.Helper()
	service, err := settings.Open(ctx, p, testKey, nil)
	if err != nil {
		t.Fatal(err)
	}
	configuration, gotRevision := service.Current()
	age := 24
	if revision == 2 {
		age = 12
	}
	if gotRevision != revision || configuration.MaxBackupAgeHours != age || len(configuration.Connections) != 1 ||
		configuration.Connections[0].Access.Credential.Token != readerToken("private-integration-token") ||
		len(configuration.Users) != 1 || configuration.Users[0].Subject != "admin" {
		t.Fatal("configuration, enrollment, or decrypted reader credential changed")
	}
	record, err := p.LoadSettings(ctx)
	if err != nil || bytes.Contains(record.Payload, []byte("private-integration-token")) {
		t.Fatal("plaintext configuration persisted", err)
	}
	changes, err := service.History(ctx)
	if err != nil || len(changes) != int(revision) || changes[0].Revision != revision {
		t.Fatal("configuration history changed", err)
	}
	targets := service.CredentialTargets()
	if len(targets) != 1 || targets[0].State.Credential.Token != readerToken("private-integration-token") {
		t.Fatal("independent reader credential was lost")
	}
	credential, err := p.GetLocalCredential(ctx, "synthetic-account")
	if err != nil || credential.Revision != 1 || string(credential.Payload) != "synthetic-opaque-credential" {
		t.Fatal("opaque local credential was lost", err)
	}
	collection := fleet.EvidenceCollectionDenied
	observationCount := 2
	if revision == 2 {
		collection = fleet.EvidenceCollectionCurrent
		observationCount = 3
	}
	snapshot, err := p.Snapshot(ctx)
	if err != nil || len(snapshot.Deployments) != 1 || snapshot.Deployments[0].ID != "synthetic-bao" ||
		snapshot.Deployments[0].Evidence.Collection != collection {
		t.Fatal("last-known observation changed", err)
	}
	history, err := firstHistory(p, ctx, "synthetic-bao")
	if err != nil || len(history) != observationCount {
		t.Fatal("observation history changed", err)
	}
	visible, err := firstActivity(p, ctx, []config.Scope{{ConnectionID: "test", Namespaces: []string{"team"}}})
	if err != nil || len(visible) == 0 {
		t.Fatal("scoped activity was lost", err)
	}
	hidden, err := firstActivity(p, ctx, []config.Scope{{ConnectionID: "test", Namespaces: []string{"other"}}})
	if err != nil || len(hidden) != 0 {
		t.Fatal("activity escaped its namespace scope", err)
	}
	plan, err := postgresPlanForFixture(ctx, p)
	if err != nil || plan.Current != plan.Supported || len(plan.Pending) != 0 {
		t.Fatal("schema history changed", err)
	}
}

func postgresPlanForFixture(ctx context.Context, p *Postgres) (SchemaPlan, error) {
	tx, err := p.pool.Begin(ctx)
	if err != nil {
		return SchemaPlan{}, err
	}
	defer func() { _ = tx.Rollback(ctx) }()
	return postgresPlan(ctx, tx, migrations)
}
