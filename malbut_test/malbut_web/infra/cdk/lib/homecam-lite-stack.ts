import * as path from "node:path";
import {
  Aws,
  CfnOutput,
  CfnParameter,
  Duration,
  Fn,
  RemovalPolicy,
  Stack,
  StackProps,
  Tags,
} from "aws-cdk-lib";
import * as codebuild from "aws-cdk-lib/aws-codebuild";
import * as cognito from "aws-cdk-lib/aws-cognito";
import * as cr from "aws-cdk-lib/custom-resources";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecr from "aws-cdk-lib/aws-ecr";
import * as iam from "aws-cdk-lib/aws-iam";
import * as kinesisvideo from "aws-cdk-lib/aws-kinesisvideo";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as nodejs from "aws-cdk-lib/aws-lambda-nodejs";
import * as logs from "aws-cdk-lib/aws-logs";
import * as route53 from "aws-cdk-lib/aws-route53";
import { Construct } from "constructs";

export interface HomecamLiteStackProps extends StackProps {
  readonly stage: string;
  readonly deviceIds: string[];
  readonly containerImageTag: string;
  readonly instanceType?: string;
  readonly projectName?: string;
  readonly gitRepositoryUrl?: string;
  readonly defaultRecordName?: string;
  readonly redirectRecordNames?: string[];
}

type DeviceResources = {
  readonly deviceId: string;
  readonly p2pChannel: kinesisvideo.CfnSignalingChannel;
  readonly storageChannel: kinesisvideo.CfnSignalingChannel;
  readonly archiveStream: kinesisvideo.CfnStream;
};

const DEVICE_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
const PROJECT_NAME_PATTERN = /^[a-z][a-z0-9-]{1,24}$/;
const RECORD_NAME_PATTERN = /^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/;
const WEBRTC_INPUT_MEDIA_TAG = "video-h264_audio-opus";
const KVS_ARCHIVE_MEDIA_TYPE = "video/h264,audio/aac";
const DEFAULT_GIT_REPOSITORY_URL = "https://github.com/SWM-malbut/malbut.git";

/**
 * Low-cost single-EC2 stack: replaces ECS Fargate + RDS + ALB + Secrets Manager
 * with a single ARM64 EC2 running Docker (Next.js + PostgreSQL 16 + Caddy HTTPS)
 * while keeping AWS KVS, Cognito, KVS/Push Lambda brokers, ECR, and CodeBuild.
 */
export class HomecamLiteStack extends Stack {
  constructor(scope: Construct, id: string, props: HomecamLiteStackProps) {
    super(scope, id, props);

    if (!/^[a-z][a-z0-9-]{1,14}$/.test(props.stage)) {
      throw new Error("stage must be 2-15 lowercase letters, numbers, or hyphens");
    }
    if (
      props.deviceIds.length === 0 ||
      new Set(props.deviceIds).size !== props.deviceIds.length ||
      props.deviceIds.some((deviceId) => !DEVICE_ID_PATTERN.test(deviceId))
    ) {
      throw new Error("deviceIds must be unique valid homecam device identifiers");
    }

    const projectName = props.projectName ?? "malbut-homecam";
    if (!PROJECT_NAME_PATTERN.test(projectName)) {
      throw new Error("projectName must be 2-25 lowercase letters, numbers, or hyphens");
    }
    const gitRepositoryUrl = props.gitRepositoryUrl ?? DEFAULT_GIT_REPOSITORY_URL;
    if (!/^https:\/\/[A-Za-z0-9._~:/?#[\]@!$&'()*+,;=-]+$/.test(gitRepositoryUrl)) {
      throw new Error("gitRepositoryUrl must be a valid HTTPS git URL");
    }
    const defaultRecordName = props.defaultRecordName ?? "malbut";
    if (!RECORD_NAME_PATTERN.test(defaultRecordName)) {
      throw new Error("defaultRecordName must be a valid DNS subdomain label");
    }
    const redirectRecordNames = props.redirectRecordNames ?? [];
    if (
      new Set(redirectRecordNames).size !== redirectRecordNames.length ||
      redirectRecordNames.some((name) => !RECORD_NAME_PATTERN.test(name))
    ) {
      throw new Error("redirectRecordNames must be unique valid DNS subdomain labels");
    }

    const prefix = `${projectName}-${props.stage}`;
    Tags.of(this).add("Project", projectName);
    Tags.of(this).add("Environment", props.stage);
    Tags.of(this).add("ManagedBy", "aws-cdk");

    const hostedZoneIdParam = new CfnParameter(this, "ParentHostedZoneId", {
      type: "String",
      description: "Existing Route 53 hosted zone ID (e.g. for hyenje29.click)",
      allowedPattern: "^Z[A-Z0-9]{1,31}$",
    });
    const hostedZoneNameParam = new CfnParameter(this, "ParentHostedZoneName", {
      type: "String",
      description: "Parent Route 53 zone name (e.g. hyenje29.click)",
    });
    const recordNameParam = new CfnParameter(this, "RecordName", {
      type: "String",
      description: "Subdomain record name (e.g. malbut or jake)",
      default: defaultRecordName,
    });
    const existingUserPoolIdParam = new CfnParameter(this, "ExistingUserPoolId", {
      type: "String",
      description: "Existing Cognito User Pool ID to reuse",
    });
    const kvsBrokerSecretParam = new CfnParameter(this, "KvsBrokerSecret", {
      type: "String",
      description: "Shared HMAC secret between web server and KVS broker Lambda",
      noEcho: true,
      minLength: 32,
    });
    const pushBrokerSecretParam = new CfnParameter(this, "PushBrokerSecret", {
      type: "String",
      description: "Shared HMAC secret between web server and Push broker Lambda",
      noEcho: true,
      minLength: 32,
    });
    const vapidSubjectParam = new CfnParameter(this, "VapidSubject", {
      type: "String",
      description: "VAPID contact URI (mailto:...)",
      allowedPattern: "^(mailto:|https://).+",
      noEcho: true,
    });
    const vapidPublicKeyParam = new CfnParameter(this, "VapidPublicKey", {
      type: "String",
      description: "Base64url VAPID public key",
      noEcho: true,
      minLength: 40,
    });
    const vapidPrivateKeyParam = new CfnParameter(this, "VapidPrivateKey", {
      type: "String",
      description: "Base64url VAPID private key",
      noEcho: true,
      minLength: 20,
    });

    const fqdn = Fn.join(".", [
      recordNameParam.valueAsString,
      hostedZoneNameParam.valueAsString,
    ]);
    const publicOrigin = Fn.join("", ["https://", fqdn]);

    // Minimal zero-cost VPC: public subnet only, no NAT Gateway, no Flow Logs.
    const vpc = new ec2.Vpc(this, "LiteVpc", {
      ipAddresses: ec2.IpAddresses.cidr("10.43.0.0/16"),
      maxAzs: 1,
      natGateways: 0,
      subnetConfiguration: [
        {
          name: "public",
          subnetType: ec2.SubnetType.PUBLIC,
          cidrMask: 24,
        },
      ],
    });

    // Reuse existing RETAINed Cognito User Pool; attach dedicated server-auth client.
    const userPoolArn = Fn.join("", [
      "arn:",
      Aws.PARTITION,
      ":cognito-idp:",
      this.region,
      ":",
      Aws.ACCOUNT_ID,
      ":userpool/",
      existingUserPoolIdParam.valueAsString,
    ]);
    const serverAuthClient = new cognito.CfnUserPoolClient(this, "ServerAuthClient", {
      userPoolId: existingUserPoolIdParam.valueAsString,
      clientName: `${prefix}-server-auth`,
      generateSecret: false,
      explicitAuthFlows: [
        "ALLOW_ADMIN_USER_PASSWORD_AUTH",
        "ALLOW_REFRESH_TOKEN_AUTH",
      ],
      preventUserExistenceErrors: "ENABLED",
      enableTokenRevocation: true,
      accessTokenValidity: 30,
      idTokenValidity: 30,
      refreshTokenValidity: 7,
      tokenValidityUnits: {
        accessToken: "minutes",
        idToken: "minutes",
        refreshToken: "days",
      },
    });

    // KVS resources per device ($0 idle; billed only by streaming/recording usage).
    const deviceResources = props.deviceIds.map((deviceId) =>
      createDeviceKvsResources(this, prefix, deviceId),
    );
    const kvsDeviceMapping = deviceResourceMapping(deviceResources);
    const channelArns = deviceResources.flatMap(({ p2pChannel, storageChannel }) => [
      p2pChannel.attrArn,
      storageChannel.attrArn,
    ]);
    const storageChannelArns = deviceResources.map(
      ({ storageChannel }) => storageChannel.attrArn,
    );
    const streamArns = deviceResources.map(({ archiveStream }) => archiveStream.attrArn);

    // KVS Broker Lambda + scoped DeviceSession role.
    const kvsBrokerRole = new iam.Role(this, "KvsBrokerExecutionRole", {
      roleName: `${prefix}-kvs-broker`,
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName(
          "service-role/AWSLambdaBasicExecutionRole",
        ),
      ],
    });
    const deviceSessionRole = new iam.Role(this, "DeviceSessionRole", {
      roleName: `${prefix}-device-session`,
      assumedBy: new iam.ArnPrincipal(kvsBrokerRole.roleArn),
      maxSessionDuration: Duration.hours(1),
    });
    deviceSessionRole.addToPolicy(
      new iam.PolicyStatement({
        actions: [
          "kinesisvideo:DescribeSignalingChannel",
          "kinesisvideo:GetSignalingChannelEndpoint",
          "kinesisvideo:GetIceServerConfig",
          "kinesisvideo:ConnectAsMaster",
        ],
        resources: channelArns,
      }),
    );
    deviceSessionRole.addToPolicy(
      new iam.PolicyStatement({
        actions: [
          "kinesisvideo:DescribeMediaStorageConfiguration",
          "kinesisvideo:JoinStorageSession",
        ],
        resources: storageChannelArns,
      }),
    );
    deviceSessionRole.addToPolicy(
      new iam.PolicyStatement({
        actions: [
          "kinesisvideo:GetDataEndpoint",
          "kinesisvideo:DescribeStream",
          "kinesisvideo:PutMedia",
        ],
        resources: streamArns,
      }),
    );
    kvsBrokerRole.addToPolicy(
      new iam.PolicyStatement({
        actions: [
          "kinesisvideo:DescribeSignalingChannel",
          "kinesisvideo:GetSignalingChannelEndpoint",
          "kinesisvideo:GetIceServerConfig",
          "kinesisvideo:ConnectAsMaster",
          "kinesisvideo:ConnectAsViewer",
        ],
        resources: channelArns,
      }),
    );
    kvsBrokerRole.addToPolicy(
      new iam.PolicyStatement({
        actions: [
          "kinesisvideo:DescribeMediaStorageConfiguration",
          "kinesisvideo:JoinStorageSession",
          "kinesisvideo:JoinStorageSessionAsViewer",
        ],
        resources: storageChannelArns,
      }),
    );
    kvsBrokerRole.addToPolicy(
      new iam.PolicyStatement({
        actions: [
          "kinesisvideo:GetDataEndpoint",
          "kinesisvideo:DescribeStream",
          "kinesisvideo:GetHLSStreamingSessionURL",
          "kinesisvideo:ListFragments",
          // Fall AI review stills (moment to +5 s).
          "kinesisvideo:GetImages",
        ],
        resources: streamArns,
      }),
    );
    deviceSessionRole.grantAssumeRole(kvsBrokerRole);

    const kvsBrokerLogGroup = new logs.LogGroup(this, "KvsBrokerLogs", {
      logGroupName: `/aws/lambda/${prefix}-kvs-broker`,
      retention: logs.RetentionDays.TWO_WEEKS,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const kvsBroker = new nodejs.NodejsFunction(this, "KvsBroker", {
      functionName: `${prefix}-kvs-broker`,
      description: "Issues scoped KVS sessions and HLS playback URLs",
      entry: path.join(__dirname, "..", "..", "aws", "kvs-broker", "index.mjs"),
      depsLockFilePath: path.join(
        __dirname,
        "..",
        "..",
        "aws",
        "kvs-broker",
        "package-lock.json",
      ),
      handler: "handler",
      runtime: lambda.Runtime.NODEJS_22_X,
      architecture: lambda.Architecture.ARM_64,
      memorySize: 512,
      timeout: Duration.seconds(15),
      reservedConcurrentExecutions: 10,
      role: kvsBrokerRole,
      logGroup: kvsBrokerLogGroup,
      bundling: {
        target: "node22",
        minify: true,
        sourceMap: true,
        nodeModules: [
          "@aws-sdk/client-kinesis-video",
          "@aws-sdk/client-kinesis-video-archived-media",
          "@aws-sdk/client-kinesis-video-signaling",
          "@aws-sdk/client-kinesis-video-webrtc-storage",
          "@aws-sdk/client-sts",
        ],
      },
      environment: {
        BROKER_SHARED_SECRET: kvsBrokerSecretParam.valueAsString,
        KVS_DEVICE_CHANNELS_JSON: kvsDeviceMapping,
        KVS_DEVICE_ROLE_ARN: deviceSessionRole.roleArn,
      },
    });
    const kvsBrokerUrl = kvsBroker.addFunctionUrl({
      authType: lambda.FunctionUrlAuthType.NONE,
      invokeMode: lambda.InvokeMode.BUFFERED,
    });

    // Push Broker Lambda + Function URL.
    const pushBrokerLogGroup = new logs.LogGroup(this, "PushBrokerLogs", {
      logGroupName: `/aws/lambda/${prefix}-push-broker`,
      retention: logs.RetentionDays.TWO_WEEKS,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const pushBroker = new nodejs.NodejsFunction(this, "PushBroker", {
      functionName: `${prefix}-push-broker`,
      description: "Encrypts and sends RFC 8291 Web Push notifications",
      entry: path.join(__dirname, "..", "..", "aws", "push-broker", "index.mjs"),
      depsLockFilePath: path.join(
        __dirname,
        "..",
        "..",
        "aws",
        "push-broker",
        "package-lock.json",
      ),
      handler: "handler",
      runtime: lambda.Runtime.NODEJS_22_X,
      architecture: lambda.Architecture.ARM_64,
      memorySize: 256,
      timeout: Duration.seconds(15),
      reservedConcurrentExecutions: 10,
      logGroup: pushBrokerLogGroup,
      bundling: {
        target: "node22",
        minify: true,
        sourceMap: true,
        nodeModules: ["web-push"],
      },
      environment: {
        BROKER_SHARED_SECRET: pushBrokerSecretParam.valueAsString,
        PUSH_VAPID_SUBJECT: vapidSubjectParam.valueAsString,
        PUSH_VAPID_PUBLIC_KEY: vapidPublicKeyParam.valueAsString,
        PUSH_VAPID_PRIVATE_KEY: vapidPrivateKeyParam.valueAsString,
      },
    });
    const pushBrokerUrl = pushBroker.addFunctionUrl({
      authType: lambda.FunctionUrlAuthType.NONE,
      invokeMode: lambda.InvokeMode.BUFFERED,
    });

    // ECR + on-demand ARM64 CodeBuild ($0 idle).
    const repository = new ecr.Repository(this, "WebRepository", {
      repositoryName: `${prefix}-web`,
      imageScanOnPush: false,
      imageTagMutability: ecr.TagMutability.IMMUTABLE,
      encryption: ecr.RepositoryEncryption.AES_256,
      emptyOnDelete: true,
      removalPolicy: RemovalPolicy.DESTROY,
      lifecycleRules: [{ maxImageCount: 5, description: "Keep recent images only" }],
    });
    const ecrRegistryHost = Fn.join("", [
      Aws.ACCOUNT_ID,
      ".dkr.ecr.",
      this.region,
      ".",
      Aws.URL_SUFFIX,
    ]);
    const imageBuilder = new codebuild.Project(this, "ImageBuilder", {
      projectName: `${prefix}-image-builder`,
      description: `On-demand ARM64 builder for ${projectName} web image`,
      buildSpec: codebuild.BuildSpec.fromObjectToYaml({
        version: "0.2",
        phases: {
          install: {
            commands: ["git --version", "docker --version", "aws --version"],
          },
          pre_build: {
            commands: [
              "printf '%s' \"$GIT_SHA\" | grep -Eq '^[0-9a-f]{40}$'",
              "git init /tmp/malbut-source",
              `git -C /tmp/malbut-source remote add origin ${gitRepositoryUrl}`,
              "git -C /tmp/malbut-source fetch --depth=1 origin \"$GIT_SHA\"",
              "git -C /tmp/malbut-source checkout --detach FETCH_HEAD",
              "test \"$(git -C /tmp/malbut-source rev-parse HEAD)\" = \"$GIT_SHA\"",
              `aws ecr get-login-password --region "$AWS_DEFAULT_REGION" | docker login --username AWS --password-stdin "${ecrRegistryHost}"`,
            ],
          },
          build: {
            commands: [
              `docker build --pull --platform linux/arm64 -t "${repository.repositoryUri}:$GIT_SHA" /tmp/malbut-source/malbut_web`,
              `docker image inspect --format '{{.Architecture}}' "${repository.repositoryUri}:$GIT_SHA" | grep -qx arm64`,
            ],
          },
          post_build: {
            commands: [`docker push "${repository.repositoryUri}:$GIT_SHA"`],
          },
        },
      }),
      environment: {
        buildImage: codebuild.LinuxArmBuildImage.AMAZON_LINUX_2023_STANDARD_3_0,
        computeType: codebuild.ComputeType.MEDIUM,
        privileged: true,
        environmentVariables: {
          GIT_SHA: { value: props.containerImageTag },
        },
      },
      concurrentBuildLimit: 1,
      timeout: Duration.minutes(30),
      queuedTimeout: Duration.minutes(15),
      grantReportGroupPermissions: false,
    });
    repository.grantPullPush(imageBuilder);

    // Single ARM64 EC2 (t4g.micro default): HTTP/HTTPS only, SSM managed (no SSH port).
    const securityGroup = new ec2.SecurityGroup(this, "WebHostSecurityGroup", {
      vpc,
      securityGroupName: `${prefix}-host-sg`,
      description: "Allow HTTP/HTTPS only for Caddy reverse proxy",
      allowAllOutbound: true,
    });
    securityGroup.addIngressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(80), "HTTP for ACME & HTTPS redirect");
    securityGroup.addIngressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(443), "HTTPS for Caddy");

    const hostRole = new iam.Role(this, "WebHostRole", {
      roleName: `${prefix}-host-role`,
      assumedBy: new iam.ServicePrincipal("ec2.amazonaws.com"),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName("AmazonSSMManagedInstanceCore"),
      ],
    });
    repository.grantPull(hostRole);
    hostRole.addToPolicy(
      new iam.PolicyStatement({
        actions: [
          "cognito-idp:AdminInitiateAuth",
          "cognito-idp:AdminRespondToAuthChallenge",
          "cognito-idp:AdminGetUser",
        ],
        resources: [userPoolArn],
      }),
    );

    const instanceProfile = new iam.CfnInstanceProfile(this, "WebHostProfile", {
      instanceProfileName: `${prefix}-host-profile`,
      roles: [hostRole.roleName],
    });

    const userData = ec2.UserData.forLinux();
    userData.addCommands(
      "set -euxo pipefail",
      // 1. Add 2 GiB swap so 1 GiB RAM (t4g.micro) runs Postgres + Next.js + Caddy smoothly.
      "if [ ! -f /swapfile ]; then fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile && echo '/swapfile none swap sw 0 0' >> /etc/fstab; fi",
      "sysctl -w vm.swappiness=20 && echo 'vm.swappiness=20' > /etc/sysctl.d/99-homecam-swap.conf",
      // 2. Install Docker + Compose v2 plugin on AL2023 ARM64.
      "dnf install -y docker cronie",
      "systemctl enable --now docker crond",
      "mkdir -p /usr/local/lib/docker/cli-plugins",
      "curl -fsSL https://github.com/docker/compose/releases/download/v2.32.4/docker-compose-linux-aarch64 -o /usr/local/lib/docker/cli-plugins/docker-compose",
      "chmod +x /usr/local/lib/docker/cli-plugins/docker-compose",
      "mkdir -p /opt/homecam/pgdata /opt/homecam/caddy_data /opt/homecam/caddy_config && chmod 700 /opt/homecam",
    );

    const launchTemplate = new ec2.CfnLaunchTemplate(this, "WebHostLaunchTemplate", {
      launchTemplateName: `${prefix}-host-lt`,
      launchTemplateData: {
        instanceType: props.instanceType ?? "t4g.micro",
        imageId: ec2.MachineImage.latestAmazonLinux2023({
          cpuType: ec2.AmazonLinuxCpuType.ARM_64,
        }).getImage(this).imageId,
        iamInstanceProfile: { arn: instanceProfile.attrArn },
        securityGroupIds: [securityGroup.securityGroupId],
        metadataOptions: {
          httpTokens: "required",
          // Hop limit 2 allows Docker bridge containers to fetch IMDSv2 IAM credentials.
          httpPutResponseHopLimit: 2,
          httpEndpoint: "enabled",
        },
        blockDeviceMappings: [
          {
            deviceName: "/dev/xvda",
            ebs: {
              volumeSize: 15,
              volumeType: "gp3",
              encrypted: true,
              deleteOnTermination: true,
            },
          },
        ],
        userData: Fn.base64(userData.render()),
        tagSpecifications: [
          {
            resourceType: "instance",
            tags: [
              { key: "Name", value: `${prefix}-host` },
              { key: "Project", value: projectName },
            ],
          },
        ],
      },
    });

    const instance = new ec2.CfnInstance(this, "WebHostInstance", {
      launchTemplate: {
        launchTemplateId: launchTemplate.ref,
        version: launchTemplate.attrLatestVersionNumber,
      },
      subnetId: vpc.publicSubnets[0]!.subnetId,
    });
    instance.node.addDependency(instanceProfile);

    const eip = new ec2.CfnEIP(this, "WebHostEip", {
      domain: "vpc",
      instanceId: instance.ref,
      tags: [{ key: "Name", value: `${prefix}-eip` }],
    });

    const parentZone = route53.HostedZone.fromHostedZoneAttributes(this, "ParentZone", {
      hostedZoneId: hostedZoneIdParam.valueAsString,
      zoneName: hostedZoneNameParam.valueAsString,
    });
    new route53.ARecord(this, "WebDnsRecord", {
      zone: parentZone,
      recordName: recordNameParam.valueAsString,
      target: route53.RecordTarget.fromIpAddresses(eip.ref),
      ttl: Duration.minutes(5),
    });
    for (const aliasRecord of redirectRecordNames) {
      const safeId = aliasRecord.replace(/[^A-Za-z0-9]/g, "");
      new route53.ARecord(this, `RedirectDnsRecord${safeId}`, {
        zone: parentZone,
        recordName: aliasRecord,
        target: route53.RecordTarget.fromIpAddresses(eip.ref),
        ttl: Duration.minutes(5),
      });
    }

    new CfnOutput(this, "HomecamUrl", { value: publicOrigin });
    new CfnOutput(this, "HostInstanceId", { value: instance.ref });
    new CfnOutput(this, "HostPublicIp", { value: eip.ref });
    new CfnOutput(this, "ContainerRepositoryUri", { value: repository.repositoryUri });
    new CfnOutput(this, "ImageBuilderProjectName", { value: imageBuilder.projectName });
    new CfnOutput(this, "CognitoUserPoolId", { value: existingUserPoolIdParam.valueAsString });
    new CfnOutput(this, "CognitoServerAuthClientId", { value: serverAuthClient.ref });
    new CfnOutput(this, "KvsBrokerFunctionUrl", { value: kvsBrokerUrl.url });
    new CfnOutput(this, "PushBrokerFunctionUrl", { value: pushBrokerUrl.url });
    new CfnOutput(this, "KvsDeviceChannelsJson", { value: kvsDeviceMapping });
  }
}

function createDeviceKvsResources(
  scope: Stack,
  prefix: string,
  deviceId: string,
): DeviceResources {
  const safeName = deviceId.replace(/[^A-Za-z0-9_.-]/g, "-");
  const constructId = deviceId.replace(/[^A-Za-z0-9]/g, "-");
  const p2pChannel = new kinesisvideo.CfnSignalingChannel(
    scope,
    `${constructId}P2pChannel`,
    {
      name: `${prefix}-${safeName}-p2p`,
      type: "SINGLE_MASTER",
      messageTtlSeconds: 60,
    },
  );
  const storageChannel = new kinesisvideo.CfnSignalingChannel(
    scope,
    `${constructId}StorageChannel`,
    {
      name: `${prefix}-${safeName}-storage`,
      type: "SINGLE_MASTER",
      messageTtlSeconds: 60,
    },
  );
  const archiveStream = new kinesisvideo.CfnStream(
    scope,
    `${constructId}ArchiveStream`,
    {
      name: `${prefix}-${safeName}-archive`,
      dataRetentionInHours: 168,
      mediaType: KVS_ARCHIVE_MEDIA_TYPE,
    },
  );
  Tags.of(p2pChannel).add("WebRtcInputMediaType", WEBRTC_INPUT_MEDIA_TAG);
  Tags.of(storageChannel).add("WebRtcInputMediaType", WEBRTC_INPUT_MEDIA_TAG);
  p2pChannel.applyRemovalPolicy(RemovalPolicy.DESTROY);
  storageChannel.applyRemovalPolicy(RemovalPolicy.DESTROY);
  archiveStream.applyRemovalPolicy(RemovalPolicy.DESTROY);

  const enableStorage = new cr.AwsCustomResource(
    scope,
    `${constructId}EnableStorage`,
    {
      installLatestAwsSdk: false,
      onCreate: {
        service: "KinesisVideo",
        action: "updateMediaStorageConfiguration",
        parameters: {
          ChannelARN: storageChannel.attrArn,
          MediaStorageConfiguration: { Status: "ENABLED", StreamARN: archiveStream.attrArn },
        },
        physicalResourceId: cr.PhysicalResourceId.of(`${prefix}-${safeName}-storage-enabled`),
      },
      onUpdate: {
        service: "KinesisVideo",
        action: "updateMediaStorageConfiguration",
        parameters: {
          ChannelARN: storageChannel.attrArn,
          MediaStorageConfiguration: { Status: "ENABLED", StreamARN: archiveStream.attrArn },
        },
        physicalResourceId: cr.PhysicalResourceId.of(`${prefix}-${safeName}-storage-enabled`),
      },
      onDelete: {
        service: "KinesisVideo",
        action: "updateMediaStorageConfiguration",
        parameters: {
          ChannelARN: storageChannel.attrArn,
          MediaStorageConfiguration: { Status: "DISABLED" },
        },
        physicalResourceId: cr.PhysicalResourceId.of(`${prefix}-${safeName}-storage-disabled`),
      },
      policy: cr.AwsCustomResourcePolicy.fromStatements([
        new iam.PolicyStatement({
          actions: ["kinesisvideo:UpdateMediaStorageConfiguration"],
          resources: [storageChannel.attrArn, archiveStream.attrArn],
        }),
      ]),
    },
  );
  enableStorage.node.addDependency(storageChannel, archiveStream);

  return { deviceId, p2pChannel, storageChannel, archiveStream };
}

function deviceResourceMapping(resources: DeviceResources[]): string {
  return JSON.stringify(
    Object.fromEntries(
      resources.map(({ deviceId, p2pChannel, storageChannel, archiveStream }) => [
        deviceId,
        {
          p2pChannelArn: p2pChannel.attrArn,
          storageChannelArn: storageChannel.attrArn,
          streamArn: archiveStream.attrArn,
        },
      ]),
    ),
  );
}
