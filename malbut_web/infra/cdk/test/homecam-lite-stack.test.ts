import assert from "node:assert/strict";
import test from "node:test";
import { App } from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import {
  type HomecamLiteStackProps,
  HomecamLiteStack,
} from "../lib/homecam-lite-stack";

function synthesizeLite(overrides: Partial<HomecamLiteStackProps> = {}) {
  const app = new App();
  const stack = new HomecamLiteStack(app, "TestHomecamLite", {
    stage: "prod",
    deviceIds: ["robot-01"],
    containerImageTag: "0123456789abcdef0123456789abcdef01234567",
    env: { account: "111122223333", region: "ap-northeast-2" },
    ...overrides,
  });
  return Template.fromStack(stack);
}

test("synthesizes low-cost single-EC2 HomecamLiteStack with HTTP/HTTPS-only access", () => {
  const template = synthesizeLite();

  template.resourceCountIs("AWS::EC2::VPC", 1);
  template.resourceCountIs("AWS::EC2::NatGateway", 0);
  template.resourceCountIs("AWS::EC2::Instance", 1);
  template.resourceCountIs("AWS::EC2::EIP", 1);
  template.resourceCountIs("AWS::ECS::Cluster", 0);
  template.resourceCountIs("AWS::RDS::DBInstance", 0);
  template.resourceCountIs("AWS::ElasticLoadBalancingV2::LoadBalancer", 0);
  template.resourceCountIs("AWS::Cognito::UserPoolClient", 1);
  template.resourceCountIs("AWS::ECR::Repository", 1);
  template.resourceCountIs("AWS::CodeBuild::Project", 1);
  template.resourceCountIs("AWS::Route53::RecordSet", 1);
  template.resourceCountIs("AWS::KinesisVideo::SignalingChannel", 2);
  template.resourceCountIs("AWS::KinesisVideo::Stream", 1);

  template.hasResourceProperties("AWS::EC2::LaunchTemplate", {
    LaunchTemplateData: Match.objectLike({
      InstanceType: "t4g.micro",
      MetadataOptions: Match.objectLike({
        HttpTokens: "required",
        HttpPutResponseHopLimit: 2,
      }),
    }),
  });

  template.hasResourceProperties("AWS::EC2::SecurityGroup", {
    SecurityGroupIngress: Match.arrayWith([
      Match.objectLike({ FromPort: 80, ToPort: 80, IpProtocol: "tcp" }),
      Match.objectLike({ FromPort: 443, ToPort: 443, IpProtocol: "tcp" }),
    ]),
  });

  const [codebuildProject] = Object.values(
    template.findResources("AWS::CodeBuild::Project"),
  );
  assert.ok(codebuildProject);
  const buildSpec = JSON.stringify(codebuildProject.Properties?.Source?.BuildSpec);
  assert.match(buildSpec, /https:\/\/github\.com\/SWM-malbut\/malbut\.git/);
});

test("supports custom repository URL, projectName, and redirect DNS records", () => {
  const template = synthesizeLite({
    projectName: "jake-homecam",
    gitRepositoryUrl: "https://github.com/hyenje/jake.git",
    defaultRecordName: "jake",
    redirectRecordNames: ["malbut"],
  });

  template.resourceCountIs("AWS::Route53::RecordSet", 2);
  const [codebuildProject] = Object.values(
    template.findResources("AWS::CodeBuild::Project"),
  );
  assert.ok(codebuildProject);
  const buildSpec = JSON.stringify(codebuildProject.Properties?.Source?.BuildSpec);
  assert.match(buildSpec, /https:\/\/github\.com\/hyenje\/jake\.git/);
});

test("rejects invalid stage, projectName, gitRepositoryUrl, or redirect records", () => {
  assert.throws(() => synthesizeLite({ stage: "PROD" }), /stage must be/);
  assert.throws(() => synthesizeLite({ projectName: "Bad_Name" }), /projectName must be/);
  assert.throws(
    () => synthesizeLite({ gitRepositoryUrl: "http://insecure.example/repo.git" }),
    /gitRepositoryUrl must be a valid HTTPS/,
  );
  assert.throws(
    () => synthesizeLite({ redirectRecordNames: ["malbut", "malbut"] }),
    /redirectRecordNames must be unique/,
  );
});
