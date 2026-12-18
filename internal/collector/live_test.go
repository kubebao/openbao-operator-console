package collector

import (
	"context"
	"os"
	"testing"
	"time"

	"github.com/kubebao/openbao-operator-console/internal/config"
	"github.com/kubebao/openbao-operator-console/internal/fleet"
)

// This test reads only the explicitly named disposable development namespace.
func TestKindOperatorProjection(t *testing.T) {
	path := os.Getenv("CONSOLE_TEST_KUBECONFIG")
	if path == "" {
		t.Skip("set CONSOLE_TEST_KUBECONFIG to the isolated console-dev cluster")
	}
	contextName := os.Getenv("CONSOLE_TEST_CONTEXT")
	if contextName == "" {
		contextName = "kind-console-dev"
	}
	group := config.APIGroup(os.Getenv("CONSOLE_TEST_API_GROUP"))
	if group != "" && group != config.APIGroupOpenBao && group != config.APIGroupKubeBao {
		t.Fatal("CONSOLE_TEST_API_GROUP must select openbao.org or kubebao.org")
	}
	version := os.Getenv("CONSOLE_TEST_OPENBAO_VERSION")
	if version == "" {
		version = "2.7.0"
	}
	reader, err := New(
		config.Connection{
			ID:         "kind-console-dev",
			Name:       "Console development",
			APIGroup:   group,
			Namespaces: []config.Namespace{{Name: "console-sample", Team: "Platform", Environment: "development", Location: "Local"}},
			Operators: []config.Operator{
				{
					ID:         "operator",
					Namespace:  "console-system",
					Deployment: "console-operator-openbao-operator-controller",
					Container:  "manager",
					Namespaces: []string{"console-sample"},
				},
			},
			Access: config.Access{Mode: config.AccessKubeconfig, Kubeconfig: path, Context: contextName},
		},
		fleet.Policy{MaxBackupAge: 24 * time.Hour, StartupGrace: 10 * time.Minute},
	)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	batch := reader.Collect(ctx, time.Now().UTC())
	if batch.Connection.Collection != "current" {
		t.Fatalf("collection = %s", batch.Connection.Collection)
	}
	if len(batch.Connection.Operators) != 1 || batch.Connection.Operators[0].Collection != "current" ||
		batch.Connection.Operators[0].UID == nil ||
		batch.Connection.Operators[0].Image == nil {
		t.Fatal("enrolled controller Deployment could not be observed")
	}
	for _, d := range batch.Deployments {
		if d.Name != "console-bao" {
			continue
		}
		if d.UID == "" || d.DesiredVersion != version || d.DesiredReplicas == nil || *d.DesiredReplicas != 1 || d.ResourceVersion == "" ||
			len(d.Conditions) == 0 || d.Evidence.AnalysisIncomplete || d.ReadyReplicas == nil || *d.ReadyReplicas != 1 ||
			d.Evidence.Collection != "current" ||
			d.OperatorID == nil ||
			*d.OperatorID != "operator" {
			t.Fatal("incomplete or unexpected projection for the one-voter fixture")
		}
		checkFixtureFindings(t, d)
		return
	}
	t.Fatal("isolated operator deployment was not observed")
}

// A ready Development fixture can report profile warnings and an etcd encryption advisory.
func checkFixtureFindings(t *testing.T, d fleet.Deployment) {
	t.Helper()
	want := map[string]fleet.Severity{}
	health := fleet.HealthHealthy
	for _, c := range d.Conditions {
		if c.ObservedGeneration != d.Generation {
			continue
		}
		switch {
		case c.Type == "EtcdEncryptionWarning" && c.Status == fleet.ConditionStatusTrue:
			want[c.Type] = fleet.SeverityInfo
		case c.Reason == "DevelopmentProfile" && ((c.Type == "SecurityRisk" && c.Status == fleet.ConditionStatusTrue) ||
			(c.Type == "ProductionReady" && c.Status == fleet.ConditionStatusFalse)):
			want[c.Type] = fleet.SeverityHigh
			health = fleet.HealthAttention
		}
	}
	for _, issue := range d.Issues {
		severity, ok := want[issue.ConditionType]
		if !ok || issue.Rule != fleet.RuleOperatorCondition || issue.Severity != severity {
			t.Fatalf("unexpected issue %s for %s with severity %s", issue.Rule, issue.ConditionType, issue.Severity)
		}
		delete(want, issue.ConditionType)
	}
	if len(want) != 0 || d.Health != health {
		t.Fatalf("missing fixture findings %v, health = %s, want %s", want, d.Health, health)
	}
}
