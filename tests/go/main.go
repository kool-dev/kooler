package main

import (
	"context"
	"fmt"
	"io"
	"os"
	"strings"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/s3"
)

func check(err error) {
	if err != nil {
		panic(err)
	}
}

func main() {
	client := s3.New(s3.Options{
		BaseEndpoint: aws.String(os.Args[1]), Region: "us-east-1", UsePathStyle: true,
		Credentials: credentials.NewStaticCredentialsProvider("local", "test-secret", ""),
	})
	ctx := context.Background()
	bucket, key := aws.String("client-test"), aws.String("go/hello.txt")
	_, err := client.PutObject(ctx, &s3.PutObjectInput{Bucket: bucket, Key: key, Body: strings.NewReader("hello")})
	check(err)
	obj, err := client.GetObject(ctx, &s3.GetObjectInput{Bucket: bucket, Key: key})
	check(err)
	data, err := io.ReadAll(obj.Body)
	check(err)
	check(obj.Body.Close())
	if string(data) != "hello" {
		panic("round trip mismatch")
	}
	_, err = client.DeleteObject(ctx, &s3.DeleteObjectInput{Bucket: bucket, Key: key})
	check(err)
	fmt.Println("Go SDK passed")
}
